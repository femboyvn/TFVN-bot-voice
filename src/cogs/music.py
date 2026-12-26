"""User-facing music and voice-session commands.

Discord replies are Vietnamese (customer UI). Developer comments stay English.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shlex
import time
from collections import deque
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import discord
from discord.ext import commands

from ..config import Settings
from ..help_ui import COMMAND_HELP, normalize_help_prefix
from ..media import (
    MediaBatch,
    MediaExtractionError,
    MediaService,
    QueuedTrack,
    SearchResult,
    format_duration,
    parse_jump_timestamp,
)
from ..music_ui import (
    PANEL_INTERACTION_TOKEN,
    AddInputResult,
    AudioSettingsValidationError,
    MusicPanelManager,
    chat_reading_at_click,
    format_audio_settings,
    format_panel_bump_interval,
    parse_name_announce,
    parse_panel_bump_interval,
)
from ..recording import (
    FinishedTake,
    RecordingBusy,
    RecordingError,
    RecordingService,
    SyncResult,
    Take,
    TakeTap,
    completion_message,
)
from ..recording_recv import (
    build_recording_sink,
    dave_session_of,
    start_receive,
    stop_receive,
)
from ..recording_ui import (
    RECORDING_PANEL_TOKEN,
    RecordingPanelManager,
    RecordingPanelState,
    due_for_refresh,
)
from ..player import (
    ControlResult,
    GuildAudioSettings,
    JumpResult,
    LoopMode,
    PlayerManager,
    PlayerSnapshot,
)
from ..playlists import (
    SERVER_OWNER_ID,
    PlaybackSession,
    PlaylistError,
    PlaylistStore,
    SavedPlaylist,
)
from ..session import (
    DEFAULT_SPEECH_QUEUE_MAX,
    SessionManager,
    VoiceSession,
    voice_event_announcement,
)
from ..soundboard import (
    InstantHit,
    S3ObjectStore,
    SoundboardEntry,
    SoundboardError,
    SoundboardService,
    format_clip_duration,
)
from ..soundboard_ui import SoundboardView
from ..spotify import is_spotify_input
from ..tts import play_tts_on_voice_client, TextToSpeech
from ..voice import (
    VoiceAccessError,
    VoiceConnectionFailed,
    channel_was_deleted,
    connect_member_voice_client,
    connect_voice_channel,
    disconnect_guild_voice_client,
    get_or_connect_voice_client,
    guild_channel_exists,
    live_voice_channel_id,
    member_voice_channel,
    same_voice_channel_error,
    voice_channel_missing,
    voice_client_is_live,
)

log = logging.getLogger(__name__)

# kind -> (GuildAudioSettings field, Vietnamese confirmation label)
_VOICE_NOTICE_FIELDS: dict[str, tuple[str, str]] = {
    "name": ("name_announce", "đọc tên người gửi"),
    "join": ("announce_join", "thông báo người tham gia"),
    "leave": ("announce_leave", "thông báo người rời đi"),
    "deafen": ("announce_deafen", "thông báo tắt âm"),
    "mute": ("announce_mute", "thông báo tắt mic"),
}


def _voice_flag(state: discord.VoiceState, name: str) -> bool:
    """True only for an explicit Discord voice-state flag.

    Missing attributes stay false. A truthy stand-in must not count as muted.
    """
    return getattr(state, name, False) is True


class MusicCog(commands.Cog, name="Music"):
    def __init__(
        self,
        bot: commands.Bot,
        settings: Settings,
        media: MediaService,
        players: PlayerManager,
        sessions: SessionManager,
        soundboard: SoundboardService | None = None,
        playlists: PlaylistStore | None = None,
    ) -> None:
        self.bot = bot
        self.settings = settings
        self.media = media
        self.players = players
        self.sessions = sessions
        self.soundboard_service = soundboard or SoundboardService.from_settings(
            settings
        )
        self.playlists = playlists or PlaylistStore(
            Path(str(settings.playlist_db_path)),
            max_per_user=settings.playlist_max_per_user,
            max_tracks=settings.playlist_max_tracks,
            max_per_server=settings.playlist_max_server,
        )
        self.music_ui = MusicPanelManager(
            self,
            command_prefix=settings.command_prefix,
        )
        remote = None
        if getattr(settings, "r2_configured", False) is True:
            remote = S3ObjectStore.from_settings(
                settings,
                prefix=str(getattr(settings, "recording_r2_prefix", "recordings")),
            )
        self.recordings = RecordingService(settings, remote=remote)
        self.recording_ui = RecordingPanelManager(self)
        self._recovered_takes: tuple[FinishedTake, ...] = ()
        self._recording_watches: dict[int, asyncio.Task[None]] = {}
        self._recording_exports: dict[int, asyncio.Task[str]] = {}
        self._recording_announcements: set[asyncio.Task[None]] = set()
        self._operation_locks: dict[int, asyncio.Lock] = {}
        self._joining_chats: dict[tuple[int, int], deque[discord.Message]] = {}
        self._join_announce_tasks: set[asyncio.Task[None]] = set()
        self._restored = False
        self._restoring = False
        self.players.add_state_listener(self.music_ui.on_player_state_change)
        self.players.add_state_listener(self._persist_playback_state)

    async def cog_load(self) -> None:
        self._recovered_takes = tuple(
            await asyncio.to_thread(self.recordings.recover_local)
        )
        await asyncio.to_thread(self.recordings.purge_local)
        await asyncio.to_thread(self.recordings.purge_remote)

    @commands.hybrid_command(
        name="record",
        description="Mở bảng ghi âm trong kênh thoại của bạn. Bấm Bắt đầu để ghi.",
    )
    @commands.guild_only()
    async def record(self, ctx: commands.Context[Any]) -> None:
        """Join the caller's room and open the shared recording panel."""
        await ctx.defer(ephemeral=True)
        async with self._operation_lock(ctx.guild.id):
            if not await self._preflight_voice_connection(ctx):
                return
            voice_client = await self._connect_for_context(ctx)
            if voice_client is None:
                return
            channel = voice_client.channel
            if channel is None:
                await ctx.send("Đã kết nối nhưng không gắn được kênh thoại.")
                return
            previous = self.recording_ui.get(ctx.guild.id)
            panel = await self.recording_ui.post_panel(
                ctx.channel,
                ctx.guild.id,
                channel.id,
                voice_channel_name=str(getattr(channel, "name", "") or "kênh thoại"),
            )
        if ctx.interaction is not None or (previous and previous.message is panel):
            await ctx.send(
                f"[Mở bảng ghi âm]({panel.jump_url})",
                ephemeral=ctx.interaction is not None,
            )

    @commands.hybrid_command(
        description="Vào kênh thoại của bạn và mở bảng điều khiển nhạc dùng chung.",
    )
    @commands.guild_only()
    async def music(self, ctx: commands.Context[Any]) -> None:
        """Join the caller's room and post its shared music control panel."""
        # Keep long-lived panels as ordinary channel messages so later edits
        # still work after the slash interaction token expires.
        await ctx.defer(ephemeral=True)
        async with self._operation_lock(ctx.guild.id):
            posted = await self._join_and_post_panel(ctx)
        if ctx.interaction is not None and posted is not None:
            _, panel = posted
            await ctx.send(f"[Mở bảng điều khiển nhạc]({panel.jump_url})", ephemeral=True)

    @commands.hybrid_command(
        description="Vào kênh thoại của bạn, mở bảng nhạc và bảng âm thanh của máy chủ.",
    )
    @commands.guild_only()
    async def soundboard(self, ctx: commands.Context[Any]) -> None:
        """Join the caller's room, post the music panel, and open the soundboard."""
        await ctx.defer()
        async with self._operation_lock(ctx.guild.id):
            posted = await self._join_and_post_panel(ctx)
            if posted is None:
                return
            channel_id, _ = posted
            try:
                entries = await self.soundboard_service.list(ctx.guild.id)
            except SoundboardError as exc:
                await ctx.send(str(exc))
                return
        view = SoundboardView(self, ctx.guild.id, channel_id, entries)
        message = await ctx.send(embed=view.render_embed(), view=view)
        view.message = message

    async def _require_chat_tts(self, ctx: commands.Context[Any]) -> bool:
        if self.settings.tts_enabled:
            return True
        await ctx.send(
            "TTS đang tắt nên bot không thể đọc tin nhắn. "
            f"Dùng `{ctx.prefix}music` để mở bảng điều khiển nhạc."
        )
        return False

    @commands.command()
    @commands.guild_only()
    async def join(self, ctx: commands.Context[Any]) -> None:
        """Join the caller's voice channel and monitor that channel's text chat via TTS."""
        if not await self._require_chat_tts(ctx):
            return
        async with self._operation_lock(ctx.guild.id):
            # Discord can deliver chat while the voice handshake is still running.
            # Keep only this attempt's new messages, scoped to the requested room.
            room_id = getattr(member_voice_channel(ctx.author), "id", None)
            key = (ctx.guild.id, room_id)
            pending: deque[discord.Message] = deque(maxlen=DEFAULT_SPEECH_QUEUE_MAX)
            if room_id is not None:
                self._joining_chats[key] = pending
            try:
                # A late disconnect event may have left the reader waiting on
                # the previous client's playback callback. Never carry its
                # queue across a new voice connection.
                existing = self.sessions.get(ctx.guild.id)
                if (
                    room_id is not None
                    and existing is not None
                    and live_voice_channel_id(ctx.guild) != existing.voice_channel_id
                ):
                    await self.sessions.stop(ctx.guild.id)
                voice_client = await self._connect_for_context(ctx)
            finally:
                self._joining_chats.pop(key, None)
            if voice_client is None:
                return

            channel = voice_client.channel
            if channel is None:
                await ctx.send("Đã kết nối nhưng không gắn được kênh thoại.")
                return

            if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                await ctx.send("Không thể bắt đầu phiên trên loại kênh này.")
                return

            already = self.sessions.is_active(ctx.guild.id)
            session = self.sessions.start(ctx.guild, channel)
            if channel.id == room_id:
                for message in pending:
                    self._offer_chat_message(session, message)
            status = "Đọc tin nhắn đang bật" if already else "Đã bật đọc tin nhắn"
            await self.music_ui.refresh(ctx.guild.id)
        await ctx.send(
            f"{status}. Bot đang theo dõi chat của kênh thoại <#{channel.id}>. "
            f"Dùng `{ctx.prefix}leave` để thoát."
        )

    @commands.hybrid_command(
        name="playlist",
        description="Xem, chỉnh sửa hoặc phát danh sách cá nhân và danh sách chung của máy chủ.",
    )
    @discord.app_commands.describe(
        arguments='Để trống để mở thư viện hoặc nhập lệnh, ví dụ play "Nhạc tối" hay server list.',
    )
    @commands.guild_only()
    async def playlist(
        self, ctx: commands.Context[Any], *, arguments: str = "",
    ) -> None:
        """Manage personal or server playlists; quote names containing spaces."""
        await ctx.defer(ephemeral=True)
        try:
            args = shlex.split(arguments)
        except ValueError:
            await ctx.send("Dấu ngoặc kép chưa đóng. Hãy kiểm tra tên danh sách.")
            return
        server = bool(args and args[0].lower() == "server")
        if server:
            args = args[1:]
        owner_id = SERVER_OWNER_ID if server else ctx.author.id
        action = args.pop(0).lower() if args else "list"
        try:
            if action in {"list", "show"}:
                if action == "show" and not args:
                    raise PlaylistError("Hãy nhập tên danh sách cần xem.")
                from ..playlist_ui import PlaylistLauncher, open_playlist_picker

                ref = " ".join(args) if action == "show" else ""
                if ctx.interaction is not None:
                    await open_playlist_picker(
                        self, ctx.interaction, ctx.guild.id, ref=ref, owner_id=owner_id,
                    )
                    return
                view = PlaylistLauncher(
                    self, ctx.guild.id, ctx.author.id,
                    ref=ref, server=server,
                )
                view.message = await ctx.send(
                    "Bấm để mở danh sách chung của máy chủ." if server
                    else "Bấm để mở danh sách phát riêng của bạn.",
                    view=view,
                )
                return
            if action == "play":
                if not await self._preflight_voice_connection(ctx):
                    return
                saved = await self.playlists.get(
                    ctx.guild.id, owner_id, " ".join(args),
                )
                self._require_playlist_tracks(saved)
                if not await self._enqueue_prepared(
                    ctx, MediaBatch(items=saved.tracks, is_playlist=True),
                ):
                    return
                message = f"Đã thêm {len(saved.tracks)} bài vào hàng đợi."
            elif action == "save":
                async with self._operation_lock(ctx.guild.id):
                    if not await self._require_voice_control(ctx):
                        return
                    tracks = self._playlist_queue_snapshot(ctx.guild.id)
                    if server:
                        self._require_server_playlist_manage(ctx.author)
                    saved = await self.playlists.create(
                        ctx.guild.id, owner_id, " ".join(args), tracks,
                    )
                message = self._playlist_saved_message(saved)
            else:
                # The final argument may contain spaces without quoting;
                # references preceding it should be quoted when necessary.
                if action == "create" and args:
                    args = [" ".join(args)]
                elif action in {"add", "rename"} and len(args) >= 2:
                    args = [args[0], " ".join(args[1:])]
                async with ctx.typing():
                    if server and action in {"create", "rename", "delete"}:
                        self._require_server_playlist_manage(ctx.author)
                    message = await self._edit_playlist(
                        ctx.guild.id, owner_id, action, args,
                    )
        except (PlaylistError, MediaExtractionError) as exc:
            message = str(exc)
        await ctx.send(
            message,
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=ctx.interaction is not None,
        )

    @staticmethod
    def _is_administrator(user: object) -> bool:
        permissions = getattr(user, "guild_permissions", None)
        return getattr(permissions, "administrator", False) is True

    @staticmethod
    def _require_server_playlist_manage(user: object) -> None:
        permissions = getattr(user, "guild_permissions", None)
        if not getattr(permissions, "manage_guild", False):
            raise PlaylistError(
                "Chỉ người có quyền Quản lý máy chủ mới sửa danh sách chung."
            )

    @staticmethod
    def _loop_message(mode: LoopMode) -> str:
        if mode is LoopMode.TRACK:
            return "Đã bật lặp bài hiện tại."
        if mode is LoopMode.QUEUE:
            return "Đã bật lặp cả hàng đợi."
        return "Đã tắt lặp."

    @staticmethod
    def _human_voice_members(channel: object) -> list:
        members = getattr(channel, "members", ()) or ()
        if not isinstance(members, (list, tuple)):
            return []
        return [
            member for member in members if not getattr(member, "bot", False)
        ]

    def _voice_voter_count(self, guild: discord.Guild, voice_channel_id: int) -> int:
        channel = guild.get_channel(voice_channel_id)
        return max(1, len(self._human_voice_members(channel)))

    def _apply_vote_skip(self, player: object, user_id: int, voter_count: int) -> str:
        status, votes, needed = player.vote_skip(user_id, voter_count=voter_count)
        if status == "skipped":
            return "Đã bỏ qua."
        if status == "already":
            return f"Bạn đã bỏ phiếu rồi ({votes}/{needed})."
        if status == "voted":
            return f"Đã ghi phiếu bỏ qua ({votes}/{needed})."
        return "Không có gì đang phát."

    @staticmethod
    def _playlist_saved_message(saved: SavedPlaylist) -> str:
        name = discord.utils.escape_mentions(
            discord.utils.escape_markdown(saved.name)
        )
        return f"Đã lưu **{name}** ({len(saved.tracks)} bài)."

    @staticmethod
    def _require_playlist_tracks(saved: SavedPlaylist) -> None:
        if not saved.tracks:
            raise PlaylistError("Danh sách trống. Hãy thêm bài trước khi phát.")

    def _playlist_queue_snapshot(self, guild_id: int) -> tuple[QueuedTrack, ...]:
        snapshot = self.ui_snapshot(guild_id)
        tracks = (
            ((snapshot.current,) if snapshot.current is not None else ())
            + snapshot.queued
            if snapshot is not None else ()
        )
        if not tracks:
            raise PlaylistError("Không có bài nào để lưu.")
        return tracks

    async def _edit_playlist(
        self, guild_id: int, owner_id: int, action: str, args: list[str],
        *, guard: Callable[[], None] | None = None,
        expected_revision: int | None = None,
    ) -> str:
        arity = {"create": 1, "add": 2, "rename": 2, "remove": 2,
                 "move": 3, "delete": 1}
        if action not in arity or len(args) != arity[action]:
            raise PlaylistError(
                "Cú pháp chưa đúng. Xem lệnh playlist trong menu Trợ giúp. "
                'Đặt tên có khoảng trắng trong dấu ngoặc kép: "Nhạc tối".'
            )
        ref = args[0]
        if action == "create":
            saved = await self.playlists.create(guild_id, owner_id, ref)
        elif action == "add":
            # Resolve ownership before doing HTTP/search work.
            await self.playlists.get(guild_id, owner_id, ref)
            batch = await self.media.prepare(args[1])
            if guard is not None:
                guard()
            saved = await self.playlists.append(guild_id, owner_id, ref, batch.items)
            message = self._playlist_saved_message(saved)
            if batch.skipped:
                message += f" Đã bỏ qua {batch.skipped} bài không khả dụng."
            if batch.truncated:
                message += " Nguồn có thêm bài; chỉ nhập tối đa 25 bài mỗi lần."
            return message
        elif action == "rename":
            saved = await self.playlists.rename(guild_id, owner_id, ref, args[1])
        elif action == "delete":
            await self.playlists.delete(guild_id, owner_id, ref)
            return "Đã xóa danh sách phát."
        else:
            try:
                position = int(args[1])
                destination = int(args[2]) if action == "move" else None
            except ValueError as exc:
                raise PlaylistError("Số thứ tự bài hát phải là số nguyên.") from exc
            saved = await self.playlists.edit_track(
                guild_id, owner_id, ref, position, destination=destination,
                expected_revision=expected_revision,
            )
        return self._playlist_saved_message(saved)

    @commands.command()
    @commands.guild_only()
    async def leave(self, ctx: commands.Context[Any]) -> None:
        """End the voice-chat session, stop music, and disconnect."""
        async with self._operation_lock(ctx.guild.id):
            session = self.sessions.get(ctx.guild.id)
            expected_channel_id = (
                session.voice_channel_id
                if session is not None and session.active
                else None
            )
            bound_missing = (
                expected_channel_id is not None
                and not guild_channel_exists(ctx.guild, expected_channel_id)
            )
            # A deleted temporary channel kicks everyone, so the room check
            # cannot be satisfied. Only an administrator may drop that client.
            if bound_missing or self._voice_client_channel_missing(ctx.guild):
                if not self._is_administrator(ctx.author):
                    await ctx.send(
                        "Chỉ quản trị viên mới buộc được bot rời kênh thoại đã xóa."
                    )
                    return
                await self._leave_voice(ctx, force=True)
                return
            if not await self._require_voice_control(
                ctx,
                expected_channel_id=expected_channel_id,
                allow_disconnected=expected_channel_id is not None,
            ):
                return
            await self._leave_voice(ctx)

    @commands.command(name="forceleave")
    @commands.guild_only()
    async def force_leave(self, ctx: commands.Context[Any]) -> None:
        """Drop a voice client stuck in a deleted temporary voice channel."""
        if not self._is_administrator(ctx.author):
            await ctx.send(
                "Chỉ quản trị viên mới buộc được bot rời kênh thoại đã xóa."
            )
            return
        async with self._operation_lock(ctx.guild.id):
            removed_channel_id = await self._stuck_deleted_voice_channel(ctx.guild)
            if removed_channel_id is None:
                if voice_client_is_live(ctx.guild, ctx.guild.voice_client):
                    await ctx.send(
                        "Bot vẫn đang ở kênh thoại. Vào phòng đó và dùng "
                        f"`{ctx.prefix}leave`."
                    )
                    return
                session = self.sessions.get(ctx.guild.id)
                if session is not None and session.active:
                    await ctx.send(
                        "Phiên thoại vẫn gắn với phòng đang còn. Vào phòng đó "
                        f"và dùng `{ctx.prefix}leave`."
                    )
                    return
                await ctx.send("Bot chưa kết nối kênh thoại.")
                return
            log.info(
                "Force-leaving deleted voice channel %s in guild %s",
                removed_channel_id,
                ctx.guild.id,
            )
            await self._leave_voice(ctx, force=True)

    @commands.command(name="nameannounce")
    @commands.guild_only()
    async def name_announce(self, ctx: commands.Context[Any], mode: str) -> None:
        """Turn speaker-name TTS prefix on or off for this guild.

        Usage: ``!tfd nameannounce on`` / ``!tfd nameannounce off``
        Default is off (message body only). When on, a run of messages from
        the same person says the name only on the first line. The value is
        also stored in the panel settings form and reused by later sessions.
        """
        if not await self._require_chat_tts(ctx):
            return
        async with self._operation_lock(ctx.guild.id):
            session = self.sessions.get(ctx.guild.id)
            if session is None or not session.active:
                await ctx.send(
                    "Chưa có phiên chat TTS. Dùng "
                    f"`{ctx.prefix}join` trước."
                )
                return
            if not await self._require_voice_control(
                ctx,
                expected_channel_id=session.voice_channel_id,
                allow_disconnected=True,
            ):
                return

            try:
                enabled = parse_name_announce(mode)
            except AudioSettingsValidationError:
                await ctx.send(
                    f"Dùng `{ctx.prefix}nameannounce on` hoặc "
                    f"`{ctx.prefix}nameannounce off`."
                )
                return

            session.set_name_announce(enabled)
            current = self.players.audio_settings(ctx.guild.id)
            if current.name_announce != enabled:
                self.players.set_audio_settings(
                    ctx.guild.id,
                    replace(current, name_announce=enabled),
                )
        if enabled:
            await ctx.send(
                "Đã bật đọc tên người gửi "
                f"(`Tên nói …`). Cùng một người nhắn liên tiếp thì chỉ đọc tên "
                f"ở tin đầu. Dùng `{ctx.prefix}nameannounce off` để tắt."
            )
        else:
            await ctx.send(
                "Đã tắt đọc tên người gửi (chỉ đọc nội dung tin nhắn). "
                f"Dùng `{ctx.prefix}nameannounce on` để bật lại."
            )

    @commands.command()
    @commands.guild_only()
    async def play(self, ctx: commands.Context[Any], *, query: str) -> None:
        """Queue a URL for playback and join the caller's voice channel."""
        await self._enqueue(ctx, query, "Đã xếp hàng")

    @commands.command(name="next")
    @commands.guild_only()
    async def add_next(self, ctx: commands.Context[Any], *, query: str) -> None:
        """Add a URL to the playback queue."""
        await self._enqueue(ctx, query, "Đã thêm vào hàng đợi")

    @commands.command()
    @commands.guild_only()
    async def pause(self, ctx: commands.Context[Any]) -> None:
        async with self._operation_lock(ctx.guild.id):
            if not await self._require_voice_control(ctx):
                return
            player = self.players.get(ctx.guild.id)
            result = player.pause() if player else ControlResult.NOT_PLAYING
        if result is ControlResult.SUCCESS:
            await ctx.send("Đã tạm dừng.")
            return
        if result is ControlResult.ALREADY_PAUSED:
            await ctx.send("Nhạc đang được tạm dừng.")
            return
        await ctx.send("Không có gì đang phát.")

    @commands.command()
    @commands.guild_only()
    async def resume(self, ctx: commands.Context[Any]) -> None:
        async with self._operation_lock(ctx.guild.id):
            if not await self._require_voice_control(ctx):
                return
            player = self.players.get(ctx.guild.id)
            result = player.resume() if player else ControlResult.NOT_PLAYING
        if result is ControlResult.SUCCESS:
            await ctx.send("Đã tiếp tục.")
            return
        await ctx.send("Phát nhạc hiện không bị tạm dừng.")

    @commands.command()
    @commands.guild_only()
    async def skip(self, ctx: commands.Context[Any]) -> None:
        async with self._operation_lock(ctx.guild.id):
            if not await self._require_voice_control(ctx):
                return
            player = self.players.get(ctx.guild.id)
            if player is None:
                message = "Không có gì đang phát."
            else:
                channel_id = getattr(
                    getattr(ctx.voice_client, "channel", None), "id", None
                ) or getattr(
                    member_voice_channel(ctx.author), "id", 0
                )
                message = self._apply_vote_skip(
                    player,
                    ctx.author.id,
                    self._voice_voter_count(ctx.guild, int(channel_id or 0)),
                )
        await ctx.send(message)

    @commands.command()
    @commands.guild_only()
    async def jump(self, ctx: commands.Context[Any], timestamp: str) -> None:
        """Jump to an ``HH:MM:SS`` position in the current track."""
        offset = parse_jump_timestamp(timestamp)
        if offset is None:
            await ctx.send(f"Thời gian không hợp lệ. Dùng `{ctx.prefix}jump HH:MM:SS`.")
            return

        async with self._operation_lock(ctx.guild.id):
            if not await self._require_voice_control(ctx):
                return
            player = self.players.get(ctx.guild.id)
            result = player.jump(offset) if player else JumpResult.NOT_PLAYING
        if result is JumpResult.SUCCESS:
            await ctx.send(f"Đã chuyển đến {format_duration(offset)}.")
            return
        if result in {JumpResult.OUT_OF_RANGE, JumpResult.UNKNOWN_DURATION}:
            await ctx.send("Thời điểm đó không tồn tại trong bài hiện tại.")
            return
        await ctx.send("Không có gì đang phát.")

    @commands.command(name="loop")
    @commands.guild_only()
    async def loop_track(self, ctx: commands.Context[Any]) -> None:
        async with self._operation_lock(ctx.guild.id):
            if not await self._require_voice_control(ctx):
                return
            player = self.players.get(ctx.guild.id)
            if not player or player.current is None:
                mode = None
            else:
                mode = player.toggle_loop()
        if mode is None:
            await ctx.send("Không có gì đang phát.")
            return
        await ctx.send(self._loop_message(mode))

    @commands.command()
    @commands.guild_only()
    async def stop(self, ctx: commands.Context[Any]) -> None:
        """Stop music and clear the queue without ending the voice session."""
        async with self._operation_lock(ctx.guild.id):
            if not await self._require_voice_control(ctx):
                return
            player = self.players.get(ctx.guild.id)
            stopped = await player.stop_music() if player is not None else False
            session_active = self.sessions.is_active(ctx.guild.id)

        if session_active:
            if stopped:
                await ctx.send(
                    "Đã dừng nhạc và xóa hàng đợi. "
                    "Phiên chat TTS vẫn đang chạy — "
                    f"dùng `{ctx.prefix}leave` để thoát."
                )
            else:
                await ctx.send(
                    "Không có gì đang phát. Phiên chat TTS vẫn đang chạy — "
                    f"dùng `{ctx.prefix}leave` để thoát."
                )
            return

        if stopped:
            await ctx.send(
                "Đã dừng nhạc và xóa hàng đợi. "
                f"Dùng `{ctx.prefix}leave` để bot rời kênh thoại."
            )
            return
        await ctx.send("Không có gì đang phát.")

    @commands.command(name="search")
    async def youtube_search(self, ctx: commands.Context[Any], *, query: str) -> None:
        """Return the first five YouTube results for a query."""
        async with ctx.typing():
            try:
                entries = await self.media.search(query)
            except MediaExtractionError as exc:
                await ctx.send(str(exc))
                return

        if not entries:
            await ctx.send("Không tìm thấy kết quả.")
            return

        lines = ["**Kết quả tìm kiếm YouTube:**"]
        for index, entry in enumerate(entries, 1):
            title = discord.utils.escape_markdown(entry.title)
            duration = format_duration(entry.duration)
            suffix = f" ({duration})" if duration else ""
            lines.append(f"{index}. [{title}](<{entry.url}>){suffix}")
        await ctx.send("\n".join(lines))

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._restored:
            return
        self._restored = True
        await self._restore_playback_sessions()
        await self._publish_recovered_recordings()

    async def _persist_playback_state(
        self, guild_id: int, snapshot: PlayerSnapshot,
    ) -> None:
        if self._restoring:
            return
        record = self.music_ui.get(guild_id)
        if record is None:
            return
        text_id = getattr(record.destination, "id", None)
        if text_id is None:
            return
        try:
            await self.playlists.save_playback(
                guild_id,
                record.voice_channel_id,
                int(text_id),
                current=snapshot.current,
                queued=snapshot.queued,
                loop_current=snapshot.loop_current,
                loop_queue=snapshot.loop_queue,
            )
        except PlaylistError:
            log.exception("Could not persist playback for guild %s", guild_id)

    async def _persist_session(
        self,
        guild_id: int,
        voice_channel_id: int,
        text_channel_id: int | None,
    ) -> None:
        if text_channel_id is None:
            return
        snapshot = self.ui_snapshot(guild_id)
        try:
            await self.playlists.save_playback(
                guild_id,
                voice_channel_id,
                text_channel_id,
                current=snapshot.current if snapshot else None,
                queued=snapshot.queued if snapshot else (),
                loop_current=bool(snapshot and snapshot.loop_current),
                loop_queue=bool(snapshot and snapshot.loop_queue),
            )
        except PlaylistError:
            log.exception("Could not persist session for guild %s", guild_id)

    async def _restore_playback_sessions(self) -> None:
        try:
            sessions = await self.playlists.list_playback()
        except PlaylistError:
            log.exception("Could not load playback sessions")
            return
        self._restoring = True
        try:
            for session in sessions:
                try:
                    await self._restore_one_session(session)
                except Exception:
                    log.exception(
                        "Could not restore playback for guild %s", session.guild_id,
                    )
        finally:
            self._restoring = False

    async def _restore_one_session(self, session: PlaybackSession) -> None:
        guild = self.bot.get_guild(session.guild_id)
        if guild is None:
            return
        voice = guild.get_channel(session.voice_channel_id)
        text = guild.get_channel(session.text_channel_id)
        if voice is None or text is None or not hasattr(text, "send"):
            return
        if not self._human_voice_members(voice):
            return
        player = await self.players.get_or_create(guild)
        player.reserve_activity()
        try:
            await connect_voice_channel(guild, voice, self.settings)
            player.loop_current = session.loop_current
            player.loop_queue = session.loop_queue
            tracks = (
                ((session.current,) if session.current is not None else ())
                + session.queued
            )
            if tracks:
                await player.enqueue_many(tracks, text)
            await self.music_ui.post_panel(text, guild.id, session.voice_channel_id)
        except VoiceConnectionFailed as exc:
            log.warning("Restore rejoin failed for guild %s: %s", guild.id, exc)
            await self._stop_after_failed_rejoin(guild)
            send = getattr(text, "send", None)
            if callable(send):
                with contextlib.suppress(discord.HTTPException, OSError):
                    await send(str(exc))
        except VoiceAccessError as exc:
            log.warning("Restore skipped for guild %s: %s", guild.id, exc)
        finally:
            player.release_activity()

    @commands.Cog.listener()
    async def on_raw_message_delete(
        self,
        payload: discord.RawMessageDeleteEvent,
    ) -> None:
        """Forget a deleted controller without touching guild playback."""
        self.music_ui.drop_message(payload.message_id)
        self.recording_ui.drop_message(payload.message_id)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Release a vanished voice room and announce a human presence change."""
        self._note_member_presence(member, before, after)
        bot_user = self.bot.user
        if bot_user is None or getattr(member, "id", None) != bot_user.id:
            return
        guild = getattr(member, "guild", None)
        if guild is None:
            return
        before_id = getattr(getattr(before, "channel", None), "id", None)
        after_id = getattr(getattr(after, "channel", None), "id", None)
        if before_id is None or before_id == after_id:
            return
        async with self._operation_lock(guild.id):
            if after_id is not None:
                # A newer join or move can finish while we wait for the lock.
                # Trust the latest room when the gateway and client agree.
                current_id = getattr(member_voice_channel(member), "id", None)
                if (
                    current_id is not None
                    and current_id != after_id
                    and current_id == live_voice_channel_id(guild)
                ):
                    if current_id == before_id:
                        return
                    after_id = current_id
                take = self.recordings.active(guild.id)
                if (
                    take is not None
                    and isinstance(before_id, int)
                    and take.voice_channel_id == before_id
                ):
                    self._begin_take_export(guild.id)
                session = self.sessions.get(guild.id)
                if (
                    session is not None
                    and session.active
                    and session.voice_channel_id == before_id
                ):
                    await self.sessions.stop(guild.id)
                await self.music_ui.invalidate_if_channel_changed(guild.id, after_id)
                await self.music_ui.refresh(guild.id)
                return
            await self._release_disconnected_voice(guild, before_id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(
        self,
        channel: discord.abc.GuildChannel,
    ) -> None:
        """Drop bindings when a temporary voice room or panel channel is deleted."""
        guild = getattr(channel, "guild", None)
        channel_id = getattr(channel, "id", None)
        if guild is None or channel_id is None:
            return
        async with self._operation_lock(guild.id):
            if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                await self._release_disconnected_voice(
                    guild,
                    channel_id,
                    require_binding=True,
                    force=True,
                )
                return
            await self.music_ui.drop_if_channel(guild.id, channel_id)

    async def _release_disconnected_voice(
        self,
        guild: discord.Guild,
        previous_channel_id: int,
        *,
        require_binding: bool = False,
        force: bool = False,
    ) -> None:
        """Clear session/panel pins after Discord already dropped the bot."""
        if voice_client_is_live(guild, guild.voice_client):
            return

        session = self.sessions.get(guild.id)
        record = self.music_ui.get(guild.id)
        session_bound = (
            session is not None
            and session.active
            and session.voice_channel_id == previous_channel_id
        )
        panel_bound = record is not None and (
            record.voice_channel_id == previous_channel_id
            or getattr(record.destination, "id", None) == previous_channel_id
        )
        take = self.recordings.active(guild.id)
        recording_bound = take is not None and take.voice_channel_id == previous_channel_id
        if require_binding and not (session_bound or panel_bound or recording_bound):
            return

        await self._stop_all_and_disconnect(
            guild,
            force=force or not guild_channel_exists(guild, previous_channel_id),
        )
        if not guild_channel_exists(guild, previous_channel_id):
            await self.music_ui.drop_if_channel(guild.id, previous_channel_id)
            return
        await self.music_ui.refresh(guild.id)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Speak voice-channel text chat while a join session is active."""
        if message.guild is None or message.author.bot:
            return
        if not self.settings.tts_enabled:
            return

        pending = self._joining_chats.get((message.guild.id, message.channel.id))
        if pending is not None:
            pending.append(message)
            return

        session = self.sessions.get(message.guild.id)
        if session is None or not session.active:
            return
        self._offer_chat_message(session, message)

    def _offer_chat_message(self, session: VoiceSession, message: discord.Message) -> None:
        # Prefer clean_content so mentions are readable speech.
        content = message.clean_content or message.content or ""
        author = getattr(message.author, "display_name", None) or str(message.author)
        session.offer_chat_message(
            author_is_bot=bool(message.author.bot),
            author_name=author,
            author_id=message.author.id,
            guild_id=message.guild.id,
            channel_id=message.channel.id,
            content=content,
            command_prefix=self.settings.command_prefix,
        )

    async def _enqueue(
        self,
        ctx: commands.Context[Any],
        query: str,
        confirmation: str,
    ) -> None:
        # Reject outsiders before starting potentially expensive yt-dlp work,
        # then repeat the check under the guild operation lock before mutation.
        if not await self._preflight_voice_connection(ctx):
            return
        async with ctx.typing():
            try:
                batch = await self.media.prepare(query)
            except MediaExtractionError as exc:
                await ctx.send(str(exc))
                return

        if await self._enqueue_prepared(ctx, batch):
            await ctx.send(self._format_enqueue_confirmation(batch, confirmation))

    async def _enqueue_prepared(
        self, ctx: commands.Context[Any], batch: MediaBatch,
    ) -> bool:
        """Append prepared metadata after rechecking room access under the lock."""
        async with self._operation_lock(ctx.guild.id):
            if not await self._preflight_voice_connection(ctx):
                return False
            # Touch an existing player before connecting so its idle deadline
            # cannot tear down the voice client during this operation.
            player = await self.players.get_or_create(ctx.guild)
            player.reserve_activity()
            try:
                voice_client = await self._connect_for_context(ctx)
                if voice_client is None:
                    return False
                await player.enqueue_many(batch.items, ctx.channel)
            finally:
                player.release_activity()
        return True

    async def ui_list_playlists(
        self, guild_id: int, owner_id: int,
    ) -> tuple[SavedPlaylist, ...]:
        return await self.playlists.list(guild_id, owner_id)

    def _playlist_interaction_guard(
        self, interaction: discord.Interaction, guild_id: int,
        voice_channel_id: int | None,
    ) -> None:
        if interaction.guild is None or interaction.guild.id != guild_id:
            raise PlaylistError("Danh sách này chỉ dùng được trong máy chủ.")
        if voice_channel_id is not None:
            error = self._interaction_access_error(
                interaction, guild_id, voice_channel_id, allow_disconnected=True,
            )
            if error:
                raise PlaylistError(error)

    async def ui_playlist_search(
        self, interaction: discord.Interaction, guild_id: int, ref: str,
        query: str, voice_channel_id: int | None = None,
        *, owner_id: int | None = None,
    ) -> tuple[SearchResult, ...]:
        library_owner = interaction.user.id if owner_id is None else owner_id
        self._playlist_interaction_guard(interaction, guild_id, voice_channel_id)
        await self.playlists.get(guild_id, library_owner, ref)
        results = await self.media.search(query, limit=5)
        self._playlist_interaction_guard(interaction, guild_id, voice_channel_id)
        return tuple(results)

    async def ui_playlist_action(
        self, interaction: discord.Interaction, guild_id: int, action: str,
        args: list[str], voice_channel_id: int | None = None,
        *, expected_revision: int | None = None,
        owner_id: int | None = None,
    ) -> str:
        library_owner = interaction.user.id if owner_id is None else owner_id

        def guard() -> None:
            self._playlist_interaction_guard(
                interaction, guild_id, voice_channel_id,
            )

        try:
            guard()
            if library_owner == SERVER_OWNER_ID and action in {
                "create", "rename", "delete",
            }:
                self._require_server_playlist_manage(interaction.user)
            if action not in {"save", "play"}:
                return await self._edit_playlist(
                    guild_id, library_owner, action, args, guard=guard,
                    expected_revision=expected_revision,
                )
            if len(args) != 1:
                raise PlaylistError("Hãy nhập tên danh sách phát.")
            channel_id = voice_channel_id
            if channel_id is None:
                member_channel = member_voice_channel(interaction.user)
                if member_channel is None:
                    raise PlaylistError("Hãy vào một kênh thoại trước.")
                live_id = live_voice_channel_id(interaction.guild)
                channel_id = live_id if live_id is not None else member_channel.id
            if action == "play":
                error = self._interaction_access_error(
                    interaction, guild_id, channel_id, allow_disconnected=True,
                )
                if error:
                    return error
                saved = await self.playlists.get(guild_id, library_owner, args[0])
                self._require_playlist_tracks(saved)
                error = await self._enqueue_interaction_batch(
                    interaction, guild_id, channel_id,
                    MediaBatch(items=saved.tracks, is_playlist=True),
                )
                return error or f"Đã thêm {len(saved.tracks)} bài vào hàng đợi."
            async with self._operation_lock(guild_id):
                error = self._interaction_access_error(
                    interaction, guild_id, channel_id,
                )
                if error:
                    return error
                tracks = self._playlist_queue_snapshot(guild_id)
                if library_owner == SERVER_OWNER_ID:
                    self._require_server_playlist_manage(interaction.user)
                saved = await self.playlists.create(
                    guild_id, library_owner, args[0], tracks,
                )
                return self._playlist_saved_message(saved)
        except (PlaylistError, MediaExtractionError) as exc:
            return str(exc)
        except Exception:
            log.exception("Playlist interaction failed in guild %s", guild_id)
            return "Không cập nhật được danh sách phát. Hãy thử lại."

    async def _connect_for_context(
        self,
        ctx: commands.Context[Any],
    ) -> discord.VoiceClient | None:
        """Connect a command caller without moving an occupied voice client."""
        try:
            voice_client = await get_or_connect_voice_client(ctx, self.settings)
        except VoiceConnectionFailed as exc:
            await ctx.send(str(exc))
            await self._stop_after_failed_rejoin(ctx.guild)
            return None
        if voice_client is not None and voice_client.channel is not None:
            await self.music_ui.invalidate_if_channel_changed(
                ctx.guild.id,
                voice_client.channel.id,
            )
        return voice_client

    async def _connect_member(
        self,
        guild: discord.Guild,
        member: object,
        *,
        expected_channel_id: int | None = None,
    ) -> discord.VoiceClient:
        """Connect *member*, and stop playback if the rejoin attempt fails."""
        try:
            return await connect_member_voice_client(
                guild,
                member,
                self.settings,
                expected_channel_id=expected_channel_id,
            )
        except VoiceConnectionFailed:
            await self._stop_after_failed_rejoin(guild)
            raise

    async def _stop_after_failed_rejoin(self, guild: discord.Guild) -> None:
        """Retire music and chat reading after a rejoin attempt has given up."""
        self._begin_take_export(guild.id)
        await self.players.remove(guild.id, disconnect=False)
        await self.sessions.stop(guild.id)
        with contextlib.suppress(PlaylistError):
            await self.playlists.clear_playback(guild.id)
        await self.music_ui.refresh(guild.id)

    async def _require_voice_control(
        self,
        ctx: commands.Context[Any],
        *,
        expected_channel_id: int | None = None,
        allow_disconnected: bool = False,
    ) -> bool:
        error = same_voice_channel_error(
            ctx.guild,
            ctx.author,
            expected_channel_id=expected_channel_id,
            allow_disconnected=allow_disconnected,
        )
        if error is None:
            return True
        await ctx.send(error)
        return False

    async def _join_and_post_panel(
        self,
        ctx: commands.Context[Any],
    ) -> tuple[int, discord.Message] | None:
        """Return the bound voice channel ID and shared panel message."""
        if not await self._preflight_voice_connection(ctx):
            return None
        player = await self.players.get_or_create(ctx.guild)
        player.reserve_activity()
        try:
            voice_client = await self._connect_for_context(ctx)
            if voice_client is None:
                return None
            channel = voice_client.channel
            if channel is None:
                await ctx.send("Đã kết nối nhưng không gắn được kênh thoại.")
                return None
            session = self.sessions.get(ctx.guild.id)
            if (
                session is not None
                and session.active
                and session.voice_channel_id != channel.id
            ):
                await self.sessions.stop(ctx.guild.id)
            panel = await self.music_ui.post_panel(
                ctx.channel,
                ctx.guild.id,
                channel.id,
            )
            await self._persist_session(
                ctx.guild.id, channel.id, getattr(ctx.channel, "id", None),
            )
            return channel.id, panel
        finally:
            player.release_activity()

    async def _preflight_voice_connection(
        self,
        ctx: commands.Context[Any],
    ) -> bool:
        """Cheap caller/room validation that also permits a new connection."""
        member_channel = member_voice_channel(ctx.author)
        if member_channel is None:
            await ctx.send("Hãy vào một kênh thoại trước.")
            return False
        # A disconnected TTS session must not pin later joins to a vanished
        # temporary room. Only a live voice client still owns a room.
        if live_voice_channel_id(ctx.guild) is None:
            error = same_voice_channel_error(
                ctx.guild,
                ctx.author,
                expected_channel_id=getattr(member_channel, "id", None),
                allow_disconnected=True,
            )
        else:
            error = same_voice_channel_error(
                ctx.guild,
                ctx.author,
                allow_disconnected=True,
            )
        if error is None:
            return True
        await ctx.send(error)
        return False

    def _operation_lock(self, guild_id: int) -> asyncio.Lock:
        """Serialize user-visible voice/player mutations for one guild."""
        return self._operation_locks.setdefault(guild_id, asyncio.Lock())

    @staticmethod
    def _format_enqueue_confirmation(
        batch: MediaBatch,
        confirmation: str = "Đã thêm vào hàng đợi",
    ) -> str:
        count = len(batch.items)
        if not batch.is_playlist:
            title = discord.utils.escape_markdown(batch.items[0].title)
            return f"{confirmation}: **{title}**"

        details: list[str] = [f"{confirmation} **{count} bài** từ playlist."]
        if batch.skipped:
            details.append(f"Đã bỏ qua {batch.skipped} mục không khả dụng.")
        if batch.truncated:
            details.append("Chỉ kiểm tra 25 mục đầu tiên.")
        return " ".join(details)

    def ui_snapshot(self, guild_id: int) -> PlayerSnapshot | None:
        player = self.players.get(guild_id)
        return player.snapshot() if player is not None else None

    def ui_tts_available(self) -> bool:
        """Return whether voice-reading controls are available globally."""
        return self.settings.tts_enabled

    def ui_title_reading_enabled(self, guild_id: int) -> bool:
        return (
            self.settings.tts_enabled
            and self.players.title_announcements_enabled(guild_id)
        )

    def ui_chat_reading_enabled(self, guild_id: int) -> bool:
        return self.settings.tts_enabled and self.sessions.is_active(guild_id)

    def ui_voice_connected(self, guild_id: int) -> bool:
        return self.ui_voice_channel_id(guild_id) is not None

    def ui_voice_channel_id(self, guild_id: int) -> int | None:
        """Return the active voice room used to validate automatic bumps."""
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return None
        return live_voice_channel_id(guild)

    def ui_audio_settings(self, guild_id: int) -> GuildAudioSettings:
        """Return this guild's process-lifetime shared audio preferences."""
        return self.players.audio_settings(guild_id)

    async def ui_list_soundboard(
        self, guild_id: int
    ) -> tuple[SoundboardEntry, ...]:
        return await self.soundboard_service.list(guild_id)

    async def ui_play_soundboard(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        sound_id: str,
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction,
                guild_id,
                voice_channel_id,
                allow_disconnected=True,
            )
            if error:
                return error
            entry = await self.soundboard_service.store.get(guild_id, sound_id)
            if entry is None:
                return "Âm thanh không còn tồn tại."
            path = await self.soundboard_service.ensure_playable(guild_id, entry)
            if path is None:
                return "Không tìm thấy tệp âm thanh này."
            guild = interaction.guild
            if guild is None:
                return "Bảng điều khiển này không còn hợp lệ."
            player = await self.players.get_or_create(guild)
            player.reserve_activity()
            try:
                try:
                    await self._connect_member(
                        guild,
                        interaction.user,
                        expected_channel_id=voice_channel_id,
                    )
                except VoiceAccessError as exc:
                    return str(exc)
            finally:
                player.release_activity()

        timeout = float(getattr(self.settings, "soundboard_max_seconds", 12)) + 5.0
        ok = await player.play_overlay(path, timeout=timeout)
        player.touch()
        if ok:
            return (
                f"Đã phát **{discord.utils.escape_markdown(entry.name)}**."
            )
        return "Không phát được âm thanh. Hãy thử lại."

    async def ui_add_soundboard(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        name: str,
        url: str,
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction,
                guild_id,
                voice_channel_id,
                allow_disconnected=True,
            )
            if error:
                return error
            guild = interaction.guild
            if guild is None:
                return "Bảng điều khiển này không còn hợp lệ."
            player = await self.players.get_or_create(guild)
            player.reserve_activity()
            try:
                try:
                    await self._connect_member(
                        guild,
                        interaction.user,
                        expected_channel_id=voice_channel_id,
                    )
                except VoiceAccessError as exc:
                    return str(exc)
            finally:
                player.release_activity()

        try:
            entry = await self.soundboard_service.add_sound(
                guild_id,
                name=name,
                url=url,
                added_by=interaction.user.id,
            )
        except SoundboardError as exc:
            return str(exc)
        except Exception:
            log.exception("Could not add soundboard clip in guild %s", guild_id)
            return "Không lưu được âm thanh. Hãy thử lại."
        return (
            f"Đã lưu **{discord.utils.escape_markdown(entry.name)}** "
            f"({format_clip_duration(entry.duration_ms)})."
        )

    async def ui_remove_soundboard(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        sound_id: str,
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction,
                guild_id,
                voice_channel_id,
            )
            if error:
                return error
            permissions = getattr(interaction.user, "guild_permissions", None)
            manage_guild = bool(getattr(permissions, "manage_guild", False))
            try:
                entry = await self.soundboard_service.remove_sound(
                    guild_id,
                    sound_id,
                    user_id=interaction.user.id,
                    manage_guild=manage_guild,
                )
            except SoundboardError as exc:
                return str(exc)
        return f"Đã xóa **{discord.utils.escape_markdown(entry.name)}**."

    async def ui_search_soundboard(self, query: str) -> tuple[InstantHit, ...]:
        try:
            return await self.soundboard_service.search_instants(query, limit=5)
        except SoundboardError:
            raise
        except Exception as exc:
            log.exception("MyInstants search failed")
            raise SoundboardError("Không tìm được âm thanh MyInstants.") from exc

    async def ui_ensure_panel_access(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        *,
        connect_if_missing: bool = False,
    ) -> bool:
        guild = interaction.guild
        if guild is None or guild.id != guild_id:
            await self._send_interaction_error(
                interaction,
                "Bảng điều khiển này chỉ dùng được trong máy chủ.",
            )
            return False
        error = same_voice_channel_error(
            guild,
            interaction.user,
            expected_channel_id=voice_channel_id,
            allow_disconnected=connect_if_missing,
        )
        if error is None:
            return True
        await self._send_interaction_error(interaction, error)
        return False

    async def ui_add_input(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        value: str,
    ) -> AddInputResult:
        normalized = value.strip()
        parsed = urlparse(normalized)
        is_url = parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)
        try:
            if not is_url and not is_spotify_input(normalized):
                results = await self.media.search(normalized, limit=5)
                if not results:
                    return AddInputResult(message="Không tìm thấy kết quả.")
                return AddInputResult(
                    message="Chọn nút số tương ứng để thêm vào hàng đợi:",
                    results=tuple(results),
                )

            batch = await self.media.prepare(normalized)
            error = await self._enqueue_interaction_batch(
                interaction,
                guild_id,
                voice_channel_id,
                batch,
            )
            if error:
                return AddInputResult(message=error)
            return AddInputResult(message=self._format_enqueue_confirmation(batch))
        except MediaExtractionError as exc:
            return AddInputResult(message=str(exc))
        except Exception:
            log.exception("Could not add music from panel in guild %s", guild_id)
            return AddInputResult(message="Không thể thêm nhạc. Hãy thử lại.")

    async def ui_enqueue_search_result(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        result: SearchResult,
    ) -> str:
        item = QueuedTrack(result.title, result.url, result.duration)
        batch = MediaBatch(items=(item,))
        try:
            error = await self._enqueue_interaction_batch(
                interaction,
                guild_id,
                voice_channel_id,
                batch,
            )
        except Exception:
            log.exception("Could not enqueue selected result in guild %s", guild_id)
            return "Không thể thêm kết quả đã chọn."
        if error:
            return error
        return self._format_enqueue_confirmation(batch)

    async def ui_pause(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction,
                guild_id,
                voice_channel_id,
            )
            if error:
                return error
            player = self.players.get(guild_id)
            result = player.pause() if player else ControlResult.NOT_PLAYING
        if result is ControlResult.SUCCESS:
            return "Đã tạm dừng."
        if result is ControlResult.ALREADY_PAUSED:
            return "Nhạc đang được tạm dừng."
        return "Không có gì đang phát."

    async def ui_resume(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction,
                guild_id,
                voice_channel_id,
            )
            if error:
                return error
            player = self.players.get(guild_id)
            result = player.resume() if player else ControlResult.NOT_PLAYING
        if result is ControlResult.SUCCESS:
            return "Đã tiếp tục."
        return "Phát nhạc hiện không bị tạm dừng."

    async def ui_skip(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction,
                guild_id,
                voice_channel_id,
            )
            if error:
                return error
            player = self.players.get(guild_id)
            if player is None:
                return "Không có gì đang phát."
            guild = interaction.guild
            voters = (
                self._voice_voter_count(guild, voice_channel_id)
                if guild is not None else 1
            )
            return self._apply_vote_skip(player, interaction.user.id, voters)

    async def ui_toggle_loop(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction,
                guild_id,
                voice_channel_id,
            )
            if error:
                return error
            player = self.players.get(guild_id)
            if player is None or player.current is None:
                return "Không có gì đang phát."
            mode = player.toggle_loop()
        return self._loop_message(mode)

    async def ui_previous(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction, guild_id, voice_channel_id,
            )
            if error:
                return error
            player = self.players.get(guild_id)
            moved = bool(player and player.previous())
        return "Đã phát bài trước." if moved else "Không có bài trước đó."

    async def ui_shuffle_queue(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction, guild_id, voice_channel_id,
            )
            if error:
                return error
            player = self.players.get(guild_id)
            if player is None:
                return "Hàng đợi trống."
            count = player.shuffle_queue()
        return f"Đã xáo trộn {count} bài đang chờ." if count else "Hàng đợi trống."

    def _queue_edit_error(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        expected_queue: tuple[QueuedTrack, ...],
    ) -> str | None:
        """Validate the displayed order under the lock before editing by position."""
        error = self._interaction_access_error(interaction, guild_id, voice_channel_id)
        if error:
            return error
        snapshot = self.ui_snapshot(guild_id)
        if snapshot is None or snapshot.queued != expected_queue:
            return "Hàng đợi đã thay đổi. Hãy kiểm tra lại danh sách rồi thử lại."
        return None

    async def ui_remove_queued(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        position: int,
        *,
        expected_queue: tuple[QueuedTrack, ...],
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._queue_edit_error(
                interaction, guild_id, voice_channel_id, expected_queue,
            )
            if error:
                return error
            player = self.players.get(guild_id)
            track = player.remove_queued(position) if player else None
        if track is None:
            return "Số thứ tự bài chờ không hợp lệ."
        title = discord.utils.escape_markdown(track.title)
        return f"Đã xóa **{title}** khỏi hàng đợi."

    async def ui_move_queued(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        position: int,
        destination: int,
        *,
        expected_queue: tuple[QueuedTrack, ...],
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._queue_edit_error(
                interaction, guild_id, voice_channel_id, expected_queue,
            )
            if error:
                return error
            player = self.players.get(guild_id)
            moved = bool(player and player.move_queued(position, destination))
        return "Đã đổi chỗ bài trong hàng đợi." if moved else "Số thứ tự không hợp lệ."

    async def ui_jump(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        offset: int,
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction,
                guild_id,
                voice_channel_id,
            )
            if error:
                return error
            player = self.players.get(guild_id)
            result = player.jump(offset) if player else JumpResult.NOT_PLAYING
        if result is JumpResult.SUCCESS:
            return f"Đã chuyển đến {format_duration(offset)}."
        if result in {JumpResult.OUT_OF_RANGE, JumpResult.UNKNOWN_DURATION}:
            return "Thời điểm đó không tồn tại trong bài hiện tại."
        return "Không có gì đang phát."

    async def ui_clear_queue(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        *,
        expected_queue: tuple[QueuedTrack, ...],
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._queue_edit_error(
                interaction, guild_id, voice_channel_id, expected_queue,
            )
            if error:
                return error
            player = self.players.get(guild_id)
            removed = await player.clear_queue() if player else 0
        if not removed:
            return "Hàng đợi đã trống."
        return f"Đã xóa {removed} bài đang chờ."

    async def ui_stop(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction,
                guild_id,
                voice_channel_id,
            )
            if error:
                return error
            player = self.players.get(guild_id)
            stopped = await player.stop_music() if player is not None else False
            session_active = self.sessions.is_active(guild_id)
        if session_active:
            return (
                "Đã dừng nhạc và xóa hàng đợi. Đọc tin nhắn vẫn đang bật."
                if stopped
                else "Không có gì đang phát. Phiên chat TTS vẫn đang chạy."
            )

        if stopped:
            return "Đã dừng nhạc và xóa hàng đợi. Bot vẫn ở kênh thoại."
        return "Không có gì đang phát."

    async def ui_toggle_title_reading(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction,
                guild_id,
                voice_channel_id,
                allow_disconnected=True,
            )
            if error:
                return error
            if not self.settings.tts_enabled:
                return "TTS đã bị tắt trong cấu hình bot."
            enabled = self.players.toggle_title_announcements(guild_id)

        if enabled:
            return "Đã bật đọc tên bài hát."
        return "Đã tắt đọc tên bài hát. Thông báo chữ vẫn được gửi."

    async def ui_toggle_chat_reading(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction,
                guild_id,
                voice_channel_id,
                allow_disconnected=True,
            )
            if error:
                return error
            if not self.settings.tts_enabled:
                return "TTS đã bị tắt trong cấu hình bot."

            guild = interaction.guild
            if guild is None:
                return "Bảng điều khiển này không còn hợp lệ."

            session = self.sessions.get(guild_id)
            active = session is not None and session.active
            if active and session.voice_channel_id != voice_channel_id:
                return "Bảng điều khiển này không còn gắn với phiên chat TTS."
            displayed = chat_reading_at_click(interaction)
            if displayed is not None and displayed != active:
                return "Đọc tin nhắn đang bật." if active else "Đọc tin nhắn đang tắt."
            if active:
                player = self.players.get(guild_id)
                music_pending = False
                if player is not None:
                    # Keep idle retirement from racing the awaited session close.
                    # Releasing the reservation starts a fresh idle deadline.
                    player.reserve_activity()
                    snapshot = player.snapshot()
                    music_pending = (
                        snapshot.current is not None or bool(snapshot.queued)
                    )
                try:
                    await self.sessions.stop(guild_id)
                finally:
                    if player is not None:
                        player.release_activity()
                voice_client = guild.voice_client
                if voice_client is not None and voice_client.is_connected():
                    if music_pending:
                        return (
                            "Đã tắt đọc tin nhắn. Nhạc vẫn tiếp tục phát "
                            "và bot vẫn ở kênh thoại."
                        )
                    return "Đã tắt đọc tin nhắn. Bot vẫn ở kênh thoại."
                return "Đã tắt đọc tin nhắn."

            player = self.players.get(guild_id)
            if player is not None:
                player.reserve_activity()
            try:
                try:
                    voice_client = await self._connect_member(
                        guild,
                        interaction.user,
                        expected_channel_id=voice_channel_id,
                    )
                except VoiceAccessError as exc:
                    return str(exc)

                channel = voice_client.channel
                if not isinstance(
                    channel,
                    (discord.VoiceChannel, discord.StageChannel),
                ):
                    return "Không thể bắt đầu đọc chat trên loại kênh này."
                self.sessions.start(guild, channel)
            finally:
                if player is not None:
                    player.release_activity()

        return "Đã bật đọc tin nhắn trong kênh thoại."

    async def ui_toggle_voice_notice(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        kind: str,
    ) -> str:
        """Toggle one shared spoken-presence preference and return the reply."""
        try:
            field_name, label = _VOICE_NOTICE_FIELDS[kind]
        except KeyError:
            return "Mục cài đặt này không còn hợp lệ."
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction,
                guild_id,
                voice_channel_id,
                allow_disconnected=True,
            )
            if error:
                return error
            if not self.settings.tts_enabled:
                return "TTS đã bị tắt trong cấu hình bot."
            current = self.players.audio_settings(guild_id)
            enabled = not bool(getattr(current, field_name))
            applied = self.players.set_audio_settings(
                guild_id,
                replace(current, **{field_name: enabled}),
            )
            if field_name == "name_announce":
                session = self.sessions.get(guild_id)
                if session is not None and session.active:
                    session.set_name_announce(applied.name_announce)
        state = "bật" if bool(getattr(applied, field_name)) else "tắt"
        return f"Đã {state} {label}."

    async def ui_leave(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction,
                guild_id,
                voice_channel_id,
            )
            if error:
                return error
            guild = interaction.guild
            if guild is None:
                return "Bảng điều khiển này không còn hợp lệ."
            had_player, had_session, disconnected = (
                await self._stop_all_and_disconnect(guild)
            )

        if had_player or had_session or disconnected:
            return (
                "Đã dừng nhạc, xóa hàng đợi, tắt đọc tin nhắn "
                "và rời kênh thoại."
            )
        return "Bot chưa kết nối kênh thoại."

    async def ui_update_audio_settings(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        settings: GuildAudioSettings,
        panel_bump_minutes: int | None = None,
    ) -> str:
        """Atomically apply settings after rechecking the bound-room user."""
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction,
                guild_id,
                voice_channel_id,
                allow_disconnected=True,
            )
            if error:
                return error
            if panel_bump_minutes is not None:
                try:
                    panel_bump_minutes = parse_panel_bump_interval(
                        str(panel_bump_minutes)
                    )
                except ValueError:
                    return (
                        "Thời gian đưa bảng lên phải là 0 hoặc số phút "
                        "từ 1 đến 1440."
                    )
            # Only merge fields editable in the form. A member may have
            # changed the separate toggles since the form was opened.
            current = self.players.audio_settings(guild_id)
            settings = replace(
                current,
                music_volume=settings.music_volume,
                duck_level=settings.duck_level if self.settings.tts_enabled else current.duck_level,
                tts_language=(
                    settings.tts_language if self.settings.tts_enabled else current.tts_language
                ),
            )
            try:
                applied = self.players.set_audio_settings(guild_id, settings)
            except (TypeError, ValueError):
                return "Cài đặt âm thanh không hợp lệ."
            if self.settings.tts_enabled:
                self.sessions.refresh_tts_language(guild_id)
                session = self.sessions.get(guild_id)
                if session is not None and session.active:
                    session.set_name_announce(applied.name_announce)
            if panel_bump_minutes is not None:
                self.music_ui.set_bump_interval_minutes(
                    guild_id,
                    panel_bump_minutes,
                )

        summary = format_audio_settings(applied, tts_available=self.settings.tts_enabled)
        message = f"Đã cập nhật cài đặt: {summary}."
        if panel_bump_minutes is not None:
            message += (
                " Tự đưa bảng lên: "
                f"{format_panel_bump_interval(panel_bump_minutes).lower()}."
            )
        if not self.settings.tts_enabled:
            message += (
                " TTS đang bị tắt; các cài đặt TTS được giữ nguyên."
                if panel_bump_minutes is not None
                else " TTS đang bị tắt; chỉ âm lượng nhạc được thay đổi."
            )
        return message

    async def _enqueue_interaction_batch(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        batch: MediaBatch,
    ) -> str | None:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(
                interaction,
                guild_id,
                voice_channel_id,
                allow_disconnected=True,
            )
            if error:
                return error
            guild = interaction.guild
            if guild is None:
                return "Bảng điều khiển này không còn hợp lệ."
            # Reserve the player so even a deliberately short idle timeout
            # cannot retire it during a slow voice handshake.
            player = await self.players.get_or_create(guild)
            player.reserve_activity()
            try:
                try:
                    await self._connect_member(
                        guild,
                        interaction.user,
                        expected_channel_id=voice_channel_id,
                    )
                except VoiceAccessError as exc:
                    return str(exc)
                channel = interaction.channel
                if channel is None:
                    return "Không thể xác định kênh để thông báo bài hát."
                await player.enqueue_many(batch.items, channel)
                return None
            finally:
                player.release_activity()

    def _interaction_access_error(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        *,
        allow_disconnected: bool = False,
    ) -> str | None:
        guild = interaction.guild
        if guild is None or guild.id != guild_id:
            return "Bảng điều khiển này không còn hợp lệ."
        extras = getattr(interaction, "extras", None)
        expected_panel = (
            extras.get(PANEL_INTERACTION_TOKEN)
            if isinstance(extras, dict)
            else None
        )
        if expected_panel is not None:
            record = self.music_ui.get(guild_id)
            if record is None or record.view is not expected_panel:
                return "Bảng điều khiển này đã được thay thế hoặc xóa."
        if isinstance(extras, dict) and RECORDING_PANEL_TOKEN in extras:
            recording = self.recording_ui.get(guild_id)
            if recording is None or recording.view is not extras[RECORDING_PANEL_TOKEN]:
                return "Bảng ghi âm này đã được thay thế hoặc xóa."
        return same_voice_channel_error(
            guild,
            interaction.user,
            expected_channel_id=voice_channel_id,
            allow_disconnected=allow_disconnected,
        )

    @staticmethod
    async def _send_interaction_error(
        interaction: discord.Interaction,
        message: str,
    ) -> None:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    def ui_recording_state(self, guild_id: int) -> RecordingPanelState:
        take = self.recordings.active(guild_id)
        if take is None:
            return RecordingPanelState(
                False, 0.0, 0, "", saving=guild_id in self._recording_exports,
            )
        return RecordingPanelState(
            True,
            take.elapsed(),
            take.speaker_count,
            take.voice_channel_name,
        )

    async def ui_start_recording(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
    ) -> str:
        """Start a take. An empty string means the panel itself is the reply."""
        async with self._operation_lock(guild_id):
            return await self._start_recording(
                interaction,
                guild_id,
                voice_channel_id,
            )

    async def _start_recording(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
    ) -> str:
        guild = interaction.guild
        error = self._interaction_access_error(interaction, guild_id, voice_channel_id)
        if error:
            return error
        if guild_id in self._recording_exports:
            return "Bot đang lưu bản ghi trước. Hãy đợi bảng ghi âm cập nhật."
        if self.recordings.active(guild_id) is not None:
            return "Kênh này đang được ghi."
        # Recording may be the first action in this room. Later music, TTS,
        # and clips must all use the same tapped player.
        player = await self.players.get_or_create(guild)
        error = self._interaction_access_error(interaction, guild_id, voice_channel_id)
        if error:
            return error
        voice_client = guild.voice_client
        channel = getattr(voice_client, "channel", None)
        channel_name = str(getattr(channel, "name", "") or "kênh thoại")
        text_channel_id = getattr(interaction.channel, "id", None)
        starter_id = getattr(interaction.user, "id", None)
        try:
            take = self.recordings.start(
                guild_id=guild_id,
                voice_channel_id=voice_channel_id,
                text_channel_id=text_channel_id if isinstance(text_channel_id, int) else None,
                starter_id=starter_id if isinstance(starter_id, int) else None,
                voice_channel_name=channel_name,
            )
        except RecordingBusy:
            return "Kênh này đang được ghi."
        except (OSError, RecordingError):
            log.exception("Could not create recording in guild %s", guild_id)
            return (
                "Không thể bắt đầu ghi âm. Hãy nhờ quản trị viên kiểm tra "
                "dung lượng và quyền ghi của bot."
            )
        try:
            sink = build_recording_sink(take, lambda: dave_session_of(voice_client))
            start_receive(voice_client, sink)
        except RecordingError as exc:
            self.recordings.abort(guild_id)
            return str(exc)
        except Exception:
            log.exception("Could not listen in guild %s", guild_id)
            self.recordings.abort(guild_id)
            return "Không nhận được tiếng từ kênh thoại."
        player.set_frame_tap(TakeTap(take))
        self._schedule_recording_watch(guild_id)
        if getattr(self.settings, "tts_enabled", False) is True:
            self._schedule_recording_announcement(guild)
        return ""

    async def ui_stop_recording(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
    ) -> str:
        async with self._operation_lock(guild_id):
            error = self._interaction_access_error(interaction, guild_id, voice_channel_id)
            if error:
                return error
            take = self.recordings.active(guild_id)
            if take is None:
                return "Chưa có bản ghi nào đang chạy."
            if take.voice_channel_id != voice_channel_id:
                return "Bảng điều khiển này không còn gắn với bản ghi."
            export = self._begin_take_export(guild_id)
        # Discord may cancel the button callback while FFmpeg or R2 is busy.
        return await asyncio.shield(export) if export is not None else ""

    def _schedule_recording_watch(self, guild_id: int) -> None:
        existing = self._recording_watches.get(guild_id)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(
            self._watch_recording(guild_id),
            name=f"record-watch-{guild_id}",
        )
        self._recording_watches[guild_id] = task

    def _schedule_recording_announcement(self, guild: discord.Guild) -> None:
        task = asyncio.create_task(
            self._announce_recording(guild),
            name=f"record-announce-{guild.id}",
        )
        self._recording_announcements.add(task)
        task.add_done_callback(self._recording_announcements.discard)

    async def _announce_recording(self, guild: discord.Guild) -> None:
        text = "Bắt đầu ghi âm"
        player = self.players.get(guild.id)
        if player is not None:
            try:
                if await player.speak_over_music(text):
                    return
            except Exception:
                log.exception("Could not speak the recording announcement over music")
        voice_client = guild.voice_client
        tts = getattr(self.bot, "tts", None)
        if (
            voice_client is None
            or not isinstance(tts, TextToSpeech)
            or not voice_client_is_live(guild, voice_client)
        ):
            return
        volume = 0.7
        raw_volume = getattr(self.settings, "default_volume", 0.7)
        if isinstance(raw_volume, (int, float)) and not isinstance(raw_volume, bool):
            volume = float(raw_volume)
        if player is not None:
            player_volume = getattr(player, "tts_volume", volume)
            if isinstance(player_volume, (int, float)) and not isinstance(player_volume, bool):
                volume = float(player_volume)
        await play_tts_on_voice_client(
            self.bot,
            voice_client,
            tts,
            text,
            volume=volume,
            skip_if_busy=True,
            frame_tap=getattr(player, "frame_tap", None),
        )

    async def _watch_recording(self, guild_id: int) -> None:
        last_edit = time.monotonic()
        last_speakers = -1
        try:
            while True:
                await asyncio.sleep(1)
                take = self.recordings.active(guild_id)
                if take is None:
                    return
                if take.limit_hit.is_set() or take.elapsed() >= self.recordings.max_seconds:
                    async with self._operation_lock(guild_id):
                        if self.recordings.active(guild_id) is take:
                            self._begin_take_export(guild_id)
                    return
                speakers = take.speaker_count
                now = time.monotonic()
                if due_for_refresh(
                    last_edit=last_edit,
                    last_speakers=last_speakers,
                    now=now,
                    speakers=speakers,
                ):
                    last_edit = now
                    last_speakers = speakers
                    await self.recording_ui.refresh(guild_id)
        except asyncio.CancelledError:
            return

    def _begin_take_export(self, guild_id: int) -> asyncio.Task[str] | None:
        """Detach under the room lock, then save without blocking voice controls."""
        take = self.recordings.detach(guild_id)
        if take is None:
            return None
        guild = self.bot.get_guild(guild_id) if hasattr(self.bot, "get_guild") else None
        voice_client = getattr(guild, "voice_client", None) if guild is not None else None
        if voice_client is not None:
            stop_receive(voice_client)
        player = self.players.get(guild_id)
        if player is not None:
            player.set_frame_tap(None)
        current = asyncio.current_task()
        watch = self._recording_watches.get(guild_id)
        if watch is not None and watch is not current:
            watch.cancel()
        self._recording_watches.pop(guild_id, None)
        export = asyncio.create_task(
            self._export_take(guild, take), name=f"record-export-{guild_id}",
        )
        self._recording_exports[guild_id] = export
        return export

    async def _export_take(self, guild: discord.Guild | None, take: Take) -> str:
        """Keep the panel in its saving state until the result is delivered."""
        guild_id = take.guild_id
        try:
            await self.recording_ui.refresh(guild_id)
            finished = await asyncio.to_thread(take.finalize)
            try:
                synced = await asyncio.to_thread(self.recordings.sync, finished)
            except Exception:
                log.exception("Could not sync recording in guild %s", guild_id)
                synced = SyncResult(synced=False, error=True, url=None)
            if not await self._send_take_result(guild, guild_id, finished, synced):
                return (
                    "Đã lưu bản ghi nhưng không gửi được vào kênh ban đầu. "
                    "Hãy liên hệ quản trị viên để lấy bản ghi."
                )
            return ""
        except Exception:
            log.exception("Could not finalize recording in guild %s", guild_id)
            return "Không tạo được tệp bản ghi. Hãy báo cho quản trị viên."
        finally:
            self._recording_exports.pop(guild_id, None)
            await self.recording_ui.refresh(guild_id)

    async def _publish_recovered_recordings(self) -> None:
        """Post takes that were assembled from chunks after a crash."""
        pending = self._recovered_takes
        self._recovered_takes = ()
        for finished in pending:
            guild = self.bot.get_guild(finished.guild_id)
            try:
                synced = await asyncio.to_thread(self.recordings.sync, finished)
            except Exception:
                log.exception(
                    "Could not sync recovered recording %s",
                    finished.session_id,
                )
                synced = SyncResult(synced=False, error=True, url=None)
            await self._send_take_result(
                guild,
                finished.guild_id,
                finished,
                synced,
            )

    async def _send_take_result(
        self,
        guild: discord.Guild | None,
        guild_id: int,
        finished: FinishedTake,
        synced: SyncResult,
    ) -> bool:
        # Reopening a panel must never redirect a take or a recovery report.
        if finished.text_channel_id is None:
            return False
        destination = self.recording_ui.destination(guild_id)
        if getattr(destination, "id", None) != finished.text_channel_id:
            destination = await self._recording_channel(finished.text_channel_id)
        if destination is None:
            return False
        limit = 25 * 1024 * 1024
        raw_limit = getattr(guild, "filesize_limit", None) if guild is not None else None
        if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit > 0:
            limit = raw_limit
        try:
            too_large = finished.zip_path.stat().st_size > limit
        except OSError:
            too_large = False

        def summary(*, attached: bool) -> str:
            return completion_message(
                finished.tracks,
                finished.duration_seconds,
                r2_synced=synced.synced,
                r2_error=synced.error,
                presigned_url=synced.url,
                attached=attached,
                too_large=too_large,
                recovered=finished.recovered,
                closed_chunks=finished.closed_chunks,
                missing_tracks=finished.missing_tracks,
            )

        mentions = discord.AllowedMentions.none()
        attached = False
        if not too_large:
            try:
                with contextlib.closing(discord.File(finished.zip_path)) as file:
                    await destination.send(
                        summary(attached=True), file=file, allowed_mentions=mentions,
                    )
                attached = True
            except (discord.HTTPException, OSError):
                log.warning("Could not attach recording in guild %s", guild_id)
        if not attached:
            try:
                await destination.send(summary(attached=False), allowed_mentions=mentions)
            except (discord.HTTPException, OSError):
                log.exception("Could not post the recording result in guild %s", guild_id)
                return False
        if finished.recovered:
            await asyncio.to_thread(self.recordings.mark_reported, finished)
        return True

    async def _recording_channel(
        self,
        channel_id: int,
    ) -> discord.abc.Messageable | None:
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.HTTPException, OSError):
                return None
        if isinstance(channel, discord.abc.Messageable):
            return channel
        return None

    async def close(self) -> None:
        for guild_id in self.recordings.active_ids():
            async with self._operation_lock(guild_id):
                self._begin_take_export(guild_id)
        if self._recording_exports:
            await asyncio.gather(*self._recording_exports.values(), return_exceptions=True)
        for task in list(self._recording_announcements):
            task.cancel()
        if self._recording_announcements:
            await asyncio.gather(
                *self._recording_announcements,
                return_exceptions=True,
            )
        await self.recording_ui.close()
        self.players.remove_state_listener(self.music_ui.on_player_state_change)
        self.players.remove_state_listener(self._persist_playback_state)
        announce_tasks = tuple(self._join_announce_tasks)
        for task in announce_tasks:
            task.cancel()
        if announce_tasks:
            await asyncio.gather(*announce_tasks, return_exceptions=True)
        await self.music_ui.close()

    def _note_member_presence(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Queue a spoken line when a human joins, leaves, mutes, or deafens."""
        if not self.settings.tts_enabled:
            return
        bot_user = self.bot.user
        bot_id = getattr(bot_user, "id", None)
        if bot_id is not None and getattr(member, "id", None) == bot_id:
            return
        if getattr(member, "bot", False) is True:
            return
        guild = getattr(member, "guild", None)
        if guild is None:
            return
        before_id = getattr(getattr(before, "channel", None), "id", None)
        after_id = getattr(getattr(after, "channel", None), "id", None)
        bot_channel_id = live_voice_channel_id(guild)
        settings = self.players.audio_settings(guild.id)
        speech = voice_event_announcement(
            member_is_bot=False,
            before_channel_id=before_id if isinstance(before_id, int) else None,
            after_channel_id=after_id if isinstance(after_id, int) else None,
            bot_channel_id=bot_channel_id,
            display_name=str(getattr(member, "display_name", "") or ""),
            before_self_muted=_voice_flag(before, "self_mute"),
            after_self_muted=_voice_flag(after, "self_mute"),
            before_server_muted=_voice_flag(before, "mute"),
            after_server_muted=_voice_flag(after, "mute"),
            before_self_deafened=_voice_flag(before, "self_deaf"),
            after_self_deafened=_voice_flag(after, "self_deaf"),
            before_server_deafened=_voice_flag(before, "deaf"),
            after_server_deafened=_voice_flag(after, "deaf"),
            announce_join=bool(settings.announce_join),
            announce_leave=bool(settings.announce_leave),
            announce_mute=bool(settings.announce_mute),
            announce_deafen=bool(settings.announce_deafen),
        )
        if speech is None or not isinstance(bot_channel_id, int):
            return
        self._schedule_join_announcement(guild.id, bot_channel_id, speech)

    def _schedule_join_announcement(
        self,
        guild_id: int,
        channel_id: int,
        name: str,
    ) -> None:
        task = asyncio.create_task(
            self._announce_join_name(guild_id, channel_id, name),
            name=f"join-announce-{guild_id}",
        )
        self._join_announce_tasks.add(task)
        task.add_done_callback(self._join_announce_tasks.discard)

    async def _announce_join_name(
        self,
        guild_id: int,
        channel_id: int,
        name: str,
    ) -> None:
        """Speak one presence line in the bot's current voice channel."""
        if not self.settings.tts_enabled:
            return
        guild = self.bot.get_guild(guild_id)
        if guild is None or live_voice_channel_id(guild) != channel_id:
            return
        session = self.sessions.get(guild_id)
        if (
            session is not None
            and session.active
            and session.voice_channel_id == channel_id
        ):
            session.enqueue_speech(name)
            return
        player = self.players.get(guild_id)
        if player is not None and await player.speak_over_music(name):
            return
        voice_client = guild.voice_client
        tts = self.players.tts_for_guild(guild_id)
        if (
            voice_client is None
            or tts is None
            or not voice_client.is_connected()
            or live_voice_channel_id(guild) != channel_id
        ):
            return
        await play_tts_on_voice_client(
            self.bot,
            voice_client,
            tts,
            name,
            volume=self.settings.default_volume,
            skip_if_busy=True,
            frame_tap=player.frame_tap if player is not None else None,
        )

    def _voice_client_channel_missing(self, guild: discord.Guild) -> bool:
        return voice_channel_missing(guild, guild.voice_client)

    async def _stuck_deleted_voice_channel(
        self,
        guild: discord.Guild,
    ) -> int | None:
        """Return a deleted channel id when the bot is stuck, else None.

        A live client whose channel still exists is a normal room and is not
        stuck, even if an older session pin points somewhere else. ``0`` means
        the cached client has no channel left to name.
        """
        voice_client = guild.voice_client
        client_channel_id = getattr(
            getattr(voice_client, "channel", None), "id", None,
        )
        if (
            voice_client_is_live(guild, voice_client)
            and isinstance(client_channel_id, int)
        ):
            if await channel_was_deleted(guild, client_channel_id):
                return client_channel_id
            return None

        candidate_ids: list[int] = []
        if isinstance(client_channel_id, int):
            candidate_ids.append(client_channel_id)
        session = self.sessions.get(guild.id)
        if session is not None and session.active:
            session_channel_id = getattr(session, "voice_channel_id", None)
            if isinstance(session_channel_id, int):
                candidate_ids.append(session_channel_id)
        record = self.music_ui.get(guild.id)
        record_channel_id = getattr(record, "voice_channel_id", None)
        if isinstance(record_channel_id, int):
            candidate_ids.append(record_channel_id)

        seen: set[int] = set()
        for channel_id in candidate_ids:
            if channel_id in seen:
                continue
            seen.add(channel_id)
            if await channel_was_deleted(guild, channel_id):
                return channel_id

        if voice_client is not None and not voice_client_is_live(guild, voice_client):
            channel = getattr(voice_client, "channel", None)
            if channel is None or (
                isinstance(client_channel_id, int)
                and not guild_channel_exists(guild, client_channel_id)
            ):
                return client_channel_id if isinstance(client_channel_id, int) else 0
        return None

    async def _refresh_or_drop_panel(self, guild: discord.Guild) -> None:
        record = self.music_ui.get(guild.id)
        channel_id = getattr(record, "voice_channel_id", None)
        if (
            record is not None
            and isinstance(channel_id, int)
            and not guild_channel_exists(guild, channel_id)
        ):
            await self.music_ui.drop_if_channel(guild.id, channel_id)
            return
        await self.music_ui.refresh(guild.id)

    async def _leave_voice(
        self,
        ctx: commands.Context[Any],
        *,
        force: bool = False,
    ) -> None:
        """Stop music, end the chat session, and disconnect from voice."""
        had_player, had_session, disconnected = (
            await self._stop_all_and_disconnect(ctx.guild, force=force)
        )

        await self._refresh_or_drop_panel(ctx.guild)

        if had_player or had_session or disconnected:
            if force:
                await ctx.send("Đã buộc bot rời kênh thoại đã xóa.")
                return
            if had_session:
                await ctx.send("Đã rời kênh thoại và dừng theo dõi chat.")
            else:
                await ctx.send("Đã rời kênh thoại.")
            return
        await ctx.send("Bot chưa kết nối kênh thoại.")

    async def _stop_all_and_disconnect(
        self,
        guild: discord.Guild,
        *,
        force: bool = False,
    ) -> tuple[bool, bool, bool]:
        """Stop music and chat reading, then leave the captured voice client."""
        self._begin_take_export(guild.id)
        voice_client = guild.voice_client
        had_player = await self.players.remove(guild.id, disconnect=False)
        had_session = await self.sessions.stop(guild.id)
        with contextlib.suppress(PlaylistError):
            await self.playlists.clear_playback(guild.id)

        disconnected = False
        if voice_client is not None:
            missing = voice_channel_missing(guild, voice_client)
            is_connected = getattr(voice_client, "is_connected", None)
            connected = False
            if callable(is_connected):
                with contextlib.suppress(Exception):
                    connected = bool(is_connected())
            if force or missing:
                disconnected = await disconnect_guild_voice_client(
                    guild,
                    expected_client=voice_client,
                    force=True,
                )
            elif connected:
                disconnected = await disconnect_guild_voice_client(
                    guild,
                    expected_client=voice_client,
                )
        return had_player, had_session, disconnected

    async def cog_command_error(
        self,
        ctx: commands.Context[Any],
        error: commands.CommandError,
    ) -> None:
        if isinstance(error, commands.UserInputError):
            prefix = normalize_help_prefix(ctx.prefix)
            name = str(ctx.command)
            usage = COMMAND_HELP.get(name, ("", ""))[0]
            hint = f"{prefix}{name} {usage}" if usage else f"{prefix}help {name}"
            if isinstance(error, commands.MissingRequiredArgument):
                await ctx.send(f"Bạn chưa nhập đủ thông tin. Dùng `{hint}`.")
            elif isinstance(error, commands.ArgumentParsingError):
                await ctx.send(f"Hãy kiểm tra dấu ngoặc kép. Dùng `{hint}`.")
            else:
                await ctx.send(f"Thông tin chưa hợp lệ. Dùng `{hint}`.")
            return
        if isinstance(error, commands.NoPrivateMessage):
            await ctx.send("Lệnh này chỉ dùng được trong máy chủ.")
            return

        original = getattr(error, "original", error)
        if isinstance(original, discord.Forbidden):
            log.warning("Discord denied permission for command %s", ctx.command)
            await ctx.send(
                "Bot thiếu quyền. Hãy nhờ quản trị viên kiểm tra quyền gửi tin nhắn, "
                "nhúng liên kết và kết nối kênh thoại của bot."
            )
            return
        log.error(
            "Command %s failed",
            ctx.command,
            exc_info=(type(original), original, original.__traceback__),
        )
        await ctx.send("Không thực hiện được lệnh. Hãy thử lại sau ít phút.")
