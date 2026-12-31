"""Shared, room-bound Discord controls for music playback.

The UI deliberately delegates voice access and mutations to ``MusicUIActions``.
This keeps interaction rendering independent from the command cog and makes the
same authorization policy usable by prefix commands and component callbacks.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import unicodedata
import weakref
from dataclasses import dataclass, field, replace
from typing import Any, Protocol, Sequence

import discord

from .help_ui import HelpMenuView, normalize_help_prefix
from .media import QueuedTrack, SearchResult, format_duration, parse_jump_timestamp
from .player import GuildAudioSettings, PlaybackState, PlayerSnapshot
from .soundboard import SoundboardEntry
from .playlists import SavedPlaylist
from .tts import normalize_tts_language

log = logging.getLogger(__name__)

SEARCH_VIEW_TIMEOUT = 120.0
CLEAR_CONFIRM_TIMEOUT = 30.0
QUEUE_PAGE_SIZE = 10
PANEL_INTERACTION_TOKEN = "tfd_music_panel_view"
MIN_PANEL_BUMP_MINUTES = 1
MAX_PANEL_BUMP_MINUTES = 1440

_NAME_ANNOUNCE_ON = frozenset(
    {"on", "true", "1", "yes", "enable", "enabled", "bật", "bat"}
)
_NAME_ANNOUNCE_OFF = frozenset(
    {"off", "false", "0", "no", "disable", "disabled", "tắt", "tat"}
)


class AudioSettingsValidationError(ValueError):
    """A requester-facing validation failure for the settings modal."""


def parse_name_announce(value: str) -> bool:
    """Parse an on/off field for speaker-name TTS."""
    normalized = unicodedata.normalize("NFC", value).strip().lower()
    if normalized in _NAME_ANNOUNCE_ON:
        return True
    if normalized in _NAME_ANNOUNCE_OFF:
        return False
    raise AudioSettingsValidationError(
        "Đọc tên người gửi phải là on hoặc off."
    )


def format_name_announce(enabled: bool) -> str:
    """Value shown in the settings modal, matching the prefix command."""
    return "on" if enabled else "off"


def _parse_percentage(value: str, *, maximum: float, error: str) -> float:
    normalized = value.strip()
    if normalized.endswith("%"):
        normalized = normalized[:-1].strip()
    normalized = normalized.replace(",", ".")
    try:
        percentage = float(normalized)
    except ValueError as exc:
        raise AudioSettingsValidationError(error) from exc
    if not math.isfinite(percentage) or not 0.0 <= percentage <= maximum:
        raise AudioSettingsValidationError(error)
    return percentage / 100.0


def parse_audio_settings(
    music_volume: str,
    duck_level: str,
    tts_language: str,
    name_announce: str,
) -> GuildAudioSettings:
    """Validate all modal fields and return one atomic runtime snapshot."""
    volume = _parse_percentage(
        music_volume,
        maximum=200.0,
        error="Âm lượng nhạc phải là số từ 0 đến 200.",
    )
    duck = _parse_percentage(
        duck_level,
        maximum=100.0,
        error="Âm lượng nhạc khi TTS phải là số từ 0 đến 100.",
    )
    try:
        language = normalize_tts_language(tts_language)
    except ValueError as exc:
        raise AudioSettingsValidationError(
            "Mã ngôn ngữ TTS không được hỗ trợ. Ví dụ: vi, en, ja, ko."
        ) from exc
    announce = parse_name_announce(name_announce)
    return GuildAudioSettings(volume, duck, language, announce)


def _format_percentage(value: float) -> str:
    return f"{value * 100:.2f}".rstrip("0").rstrip(".")


def parse_panel_bump_interval(value: str) -> int:
    """Parse the shared automatic panel-repost interval in whole minutes."""
    normalized = value.strip()
    try:
        minutes = int(normalized)
    except ValueError as exc:
        raise AudioSettingsValidationError(
            "Thời gian đưa bảng lên phải là 0 hoặc số phút từ 1 đến 1440."
        ) from exc
    if minutes != 0 and not (
        MIN_PANEL_BUMP_MINUTES <= minutes <= MAX_PANEL_BUMP_MINUTES
    ):
        raise AudioSettingsValidationError(
            "Thời gian đưa bảng lên phải là 0 hoặc số phút từ 1 đến 1440."
        )
    return minutes


def format_panel_bump_interval(minutes: int) -> str:
    """Render a concise public description of automatic panel reposting."""
    return "Tắt" if minutes == 0 else f"Mỗi {minutes} phút"


def _on_off(enabled: bool) -> str:
    return "Bật" if enabled else "Tắt"


def format_audio_settings(settings: GuildAudioSettings, *, tts_available: bool = True) -> str:
    """Render shared audio settings for embeds and confirmations."""
    if not tts_available:
        return f"Nhạc: {_format_percentage(settings.music_volume)}% · TTS: Tắt"
    return (
        f"Nhạc: {_format_percentage(settings.music_volume)}% · "
        f"Nhạc còn lại khi TTS: {_format_percentage(settings.duck_level)}% · "
        f"TTS: {settings.tts_language} · "
        f"Đọc tên: {_on_off(settings.name_announce)} · "
        f"Tham gia: {_on_off(settings.announce_join)} · "
        f"Rời đi: {_on_off(settings.announce_leave)} · "
        f"Tắt âm: {_on_off(settings.announce_deafen)} · "
        f"Tắt mic: {_on_off(settings.announce_mute)}"
    )


@dataclass(frozen=True, slots=True)
class AddInputResult:
    """Outcome of submitting the add-music modal.

    URLs normally return a confirmation in ``message``. Plain searches return
    up to five choices in ``results`` for the requester to select.
    """

    message: str | None = None
    results: tuple[SearchResult, ...] = ()


class MusicUIActions(Protocol):
    """Cog-owned operations required by the interaction UI.

    ``ui_ensure_panel_access`` sends its own ephemeral denial when returning
    ``False``. ``connect_if_missing=True`` means a disconnected bound-room user
    may continue; actual reconnection happens inside actions such as adding
    music or enabling chat reading after the interaction has been deferred.
    """

    def ui_snapshot(self, guild_id: int) -> PlayerSnapshot | None: ...

    async def ui_list_playlists(
        self, guild_id: int, owner_id: int,
    ) -> tuple[SavedPlaylist, ...]: ...

    async def ui_playlist_action(
        self, interaction: discord.Interaction, guild_id: int, action: str,
        args: list[str], voice_channel_id: int | None = None,
        *, expected_revision: int | None = None,
        owner_id: int | None = None,
    ) -> str: ...

    async def ui_playlist_search(
        self, interaction: discord.Interaction, guild_id: int, ref: str,
        query: str, voice_channel_id: int | None = None,
        *, owner_id: int | None = None,
    ) -> tuple[SearchResult, ...]: ...

    def ui_tts_available(self) -> bool: ...

    def ui_title_reading_enabled(self, guild_id: int) -> bool: ...

    def ui_chat_reading_enabled(self, guild_id: int) -> bool: ...

    def ui_voice_connected(self, guild_id: int) -> bool: ...

    def ui_voice_channel_id(self, guild_id: int) -> int | None: ...

    def ui_audio_settings(self, guild_id: int) -> GuildAudioSettings: ...

    async def ui_ensure_panel_access(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        *,
        connect_if_missing: bool = False,
    ) -> bool: ...

    async def ui_add_input(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        value: str,
    ) -> AddInputResult: ...

    async def ui_enqueue_search_result(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        result: SearchResult,
    ) -> str: ...

    async def ui_pause(
        self, interaction: discord.Interaction, guild_id: int, voice_channel_id: int
    ) -> str: ...

    async def ui_resume(
        self, interaction: discord.Interaction, guild_id: int, voice_channel_id: int
    ) -> str: ...

    async def ui_skip(
        self, interaction: discord.Interaction, guild_id: int, voice_channel_id: int
    ) -> str: ...

    async def ui_toggle_loop(
        self, interaction: discord.Interaction, guild_id: int, voice_channel_id: int
    ) -> str: ...

    async def ui_previous(
        self, interaction: discord.Interaction, guild_id: int, voice_channel_id: int
    ) -> str: ...

    async def ui_shuffle_queue(
        self, interaction: discord.Interaction, guild_id: int, voice_channel_id: int
    ) -> str: ...

    async def ui_remove_queued(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        position: int,
        *,
        expected_queue: tuple[QueuedTrack, ...],
    ) -> str: ...

    async def ui_move_queued(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        position: int,
        destination: int,
        *,
        expected_queue: tuple[QueuedTrack, ...],
    ) -> str: ...

    async def ui_jump(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        offset: int,
    ) -> str: ...

    async def ui_clear_queue(
        self, interaction: discord.Interaction, guild_id: int, voice_channel_id: int,
        *, expected_queue: tuple[QueuedTrack, ...],
    ) -> str: ...

    async def ui_stop(
        self, interaction: discord.Interaction, guild_id: int, voice_channel_id: int
    ) -> str: ...

    async def ui_toggle_title_reading(
        self, interaction: discord.Interaction, guild_id: int, voice_channel_id: int
    ) -> str: ...

    async def ui_toggle_chat_reading(
        self, interaction: discord.Interaction, guild_id: int, voice_channel_id: int
    ) -> str: ...

    async def ui_toggle_voice_notice(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        kind: str,
    ) -> str: ...

    async def ui_leave(
        self, interaction: discord.Interaction, guild_id: int, voice_channel_id: int
    ) -> str: ...

    async def ui_update_audio_settings(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        settings: GuildAudioSettings,
        panel_bump_minutes: int,
    ) -> str: ...

    async def ui_list_soundboard(
        self, guild_id: int
    ) -> tuple[SoundboardEntry, ...]: ...

    async def ui_play_soundboard(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        sound_id: str,
    ) -> str: ...

    async def ui_add_soundboard(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        name: str,
        url: str,
    ) -> str: ...

    async def ui_remove_soundboard(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        voice_channel_id: int,
        sound_id: str,
    ) -> str: ...


def _track_title(track: object, *, maximum: int = 180) -> str:
    title = discord.utils.escape_markdown(str(getattr(track, "title", "Không có tiêu đề")))
    return title if len(title) <= maximum else f"{title[: maximum - 1]}…"


def _track_line(
    track: object,
    index: int,
    *,
    include_link: bool = False,
) -> str:
    title = _track_title(track)
    url = getattr(track, "webpage_url", None)
    duration = format_duration(getattr(track, "duration", None))
    # Queue fields have strict Discord size limits. Link only the single
    # current-track row and omit unusually long URLs rather than failing edits.
    rendered = (
        f"[{title}](<{url}>)"
        if include_link and isinstance(url, str) and len(url) <= 700
        else title
    )
    return f"{index}. {rendered}{f' · {duration}' if duration else ''}"


def _state_text(state: PlaybackState) -> str:
    return {
        PlaybackState.IDLE: "Đang rảnh",
        PlaybackState.LOADING: "Đang tải",
        PlaybackState.PLAYING: "Đang phát",
        PlaybackState.PAUSED: "Đã tạm dừng",
    }.get(state, "Đang rảnh")


def build_music_embed(
    voice_channel_id: int,
    snapshot: PlayerSnapshot | None,
    audio_settings: GuildAudioSettings | None = None,
    panel_bump_minutes: int | None = None,
    *,
    tts_available: bool = True,
) -> discord.Embed:
    """Render the public panel state from an immutable player snapshot."""
    state = snapshot.state if snapshot is not None else PlaybackState.IDLE
    color = {
        PlaybackState.PLAYING: discord.Color.green(),
        PlaybackState.PAUSED: discord.Color.gold(),
        PlaybackState.LOADING: discord.Color.blurple(),
    }.get(state, discord.Color.light_grey())
    embed = discord.Embed(title="Bảng điều khiển nhạc", color=color)
    embed.add_field(name="Kênh thoại", value=f"<#{voice_channel_id}>", inline=True)
    embed.add_field(name="Trạng thái", value=_state_text(state), inline=True)

    current = snapshot.current if snapshot is not None else None
    if current is None:
        current_text = "Không có bài nào."
    else:
        current_text = _track_line(current, 1, include_link=True).partition(". ")[2]
    embed.add_field(name="Bài hiện tại", value=current_text, inline=False)

    queued = snapshot.queued if snapshot is not None else ()
    if snapshot is not None and snapshot.loop_queue:
        loop_text = "Hàng đợi"
    elif snapshot is not None and snapshot.loop_current:
        loop_text = "Bài"
    else:
        loop_text = "Tắt"
    embed.add_field(name="Lặp", value=loop_text, inline=True)
    embed.add_field(name="Đang chờ", value=str(len(queued)), inline=True)
    if audio_settings is not None:
        embed.add_field(
            name="Cài đặt âm thanh",
            value=format_audio_settings(audio_settings, tts_available=tts_available),
            inline=False,
        )
    if panel_bump_minutes is not None:
        embed.add_field(
            name="Tự đưa bảng lên",
            value=format_panel_bump_interval(panel_bump_minutes),
            inline=True,
        )
    next_tracks = "\n".join(_track_line(track, index) for index, track in enumerate(queued[:5], 1))
    embed.add_field(name="Tiếp theo", value=next_tracks or "Hàng đợi trống.", inline=False)
    embed.set_footer(text="Mọi thành viên trong kênh thoại đều có thể điều khiển.")
    return embed


async def _send_ephemeral(
    interaction: discord.Interaction,
    content: str,
    *,
    view: discord.ui.View | None = None,
    embed: discord.Embed | None = None,
) -> object | None:
    # discord.py expects absent components to be omitted. Passing view=None
    # to a follow-up webhook raises before the message reaches Discord.
    options: dict[str, Any] = {}
    if view is not None:
        options["view"] = view
    if embed is not None:
        options["embed"] = embed
    if interaction.response.is_done():
        return await interaction.followup.send(
            content, ephemeral=True, wait=True, **options,
        )
    await interaction.response.send_message(content, ephemeral=True, **options)
    if view is None:
        return None
    with contextlib.suppress(discord.HTTPException, AttributeError):
        return await interaction.original_response()
    return None


def _disable(view: discord.ui.View) -> None:
    for child in view.children:
        if hasattr(child, "disabled"):
            child.disabled = True


class _RequesterView(discord.ui.View):
    def __init__(self, requester_id: int, *, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self.requester_id = requester_id
        self.message: object | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.requester_id:
            return True
        await _send_ephemeral(interaction, "Chỉ người mở bảng này mới có thể sử dụng.")
        return False

    async def on_timeout(self) -> None:
        _disable(self)
        if self.message is not None:
            with contextlib.suppress(discord.HTTPException, AttributeError):
                await self.message.edit(view=self)


class SearchResultButton(discord.ui.Button):
    """Numbered button mapped to one result in its requester-only view."""

    def __init__(self, result_index: int) -> None:
        super().__init__(
            label=str(result_index + 1),
            style=discord.ButtonStyle.primary,
            custom_id=f"music:search-result:{result_index}",
            row=0,
        )
        self.result_index = result_index

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, SearchResultView):
            await _send_ephemeral(interaction, "Kết quả tìm kiếm đã hết hạn.")
            return
        await view.select_result(interaction, self.result_index)


class SearchResultView(_RequesterView):
    """Requester-bound numbered buttons for up to five YouTube results."""

    def __init__(
        self,
        actions: MusicUIActions,
        manager: MusicPanelManager,
        guild_id: int,
        voice_channel_id: int,
        requester_id: int,
        results: Sequence[SearchResult],
        *,
        panel_view: MusicPanelView | None = None,
    ) -> None:
        super().__init__(requester_id, timeout=SEARCH_VIEW_TIMEOUT)
        self.actions = actions
        self.manager = manager
        self.guild_id = guild_id
        self.voice_channel_id = voice_channel_id
        self.panel_view = panel_view
        self.results = tuple(results[:5])
        self._consume_lock = asyncio.Lock()
        self._consumed = False
        for index in range(len(self.results)):
            self.add_item(SearchResultButton(index))

    def render_embed(self) -> discord.Embed:
        """Show the exact numbered mapping used by the result buttons."""
        lines: list[str] = []
        for index, result in enumerate(self.results, 1):
            raw_title = result.title.strip() or "Không có tiêu đề"
            title = discord.utils.escape_markdown(raw_title)
            if len(title) > 180:
                title = f"{title[:179]}…"
            url = result.url
            rendered = (
                f"[{title}](<{url}>)"
                if isinstance(url, str) and url and len(url) <= 300
                else title
            )
            duration = format_duration(result.duration)
            lines.append(
                f"**{index}.** {rendered}{f' · {duration}' if duration else ''}"
            )
        embed = discord.Embed(
            title="Kết quả tìm kiếm YouTube",
            description="\n".join(lines) or "Không tìm thấy kết quả.",
            color=discord.Color.blurple(),
        )
        embed.set_footer(text="Bấm nút số tương ứng để thêm bài vào hàng đợi.")
        return embed

    async def select_result(
        self,
        interaction: discord.Interaction,
        result_index: int,
    ) -> None:
        try:
            if not isinstance(result_index, int) or result_index < 0:
                raise IndexError
            result = self.results[result_index]
        except (IndexError, TypeError):
            await _send_ephemeral(interaction, "Kết quả tìm kiếm không còn hợp lệ.")
            return
        allowed = await self.ensure_access(interaction)
        if not allowed:
            return
        if not await self.consume():
            await _send_ephemeral(interaction, "Kết quả này đã được sử dụng.")
            return

        # Claim the requester-only result before the first network await after
        # access validation. Discord can deliver two rapid button interactions
        # before the disabled component edit reaches the client.
        self.stop()
        _disable(self)
        # A component update defer keeps the ephemeral result message as the
        # original response, so edit_original_response below disables this
        # result view rather than editing a separate "thinking" response.
        await interaction.response.defer(ephemeral=True)
        message = await self.actions.ui_enqueue_search_result(
            interaction,
            self.guild_id,
            self.voice_channel_id,
            result,
        )
        with contextlib.suppress(discord.HTTPException):
            await interaction.edit_original_response(view=self)
        await interaction.followup.send(message, ephemeral=True)
        await self.manager.refresh(self.guild_id)

    async def consume(self) -> bool:
        """Atomically reserve this one-shot result view."""
        async with self._consume_lock:
            if self._consumed:
                return False
            self._consumed = True
            return True

    async def ensure_access(self, interaction: discord.Interaction) -> bool:
        if self.panel_view is not None:
            return await self.panel_view.ensure_access(
                interaction,
                connect_if_missing=True,
            )
        return await self.actions.ui_ensure_panel_access(
            interaction,
            self.guild_id,
            self.voice_channel_id,
            connect_if_missing=True,
        )


class AddMusicModal(discord.ui.Modal, title="Tìm / thêm nhạc"):
    query = discord.ui.TextInput(
        label="Tên bài, URL YouTube hoặc Spotify",
        placeholder="Nhập tên bài, dán YouTube hoặc Spotify…",
        required=True,
        max_length=500,
    )

    def __init__(
        self,
        actions: MusicUIActions,
        manager: MusicPanelManager,
        guild_id: int,
        voice_channel_id: int,
        *,
        panel_view: MusicPanelView | None = None,
    ) -> None:
        super().__init__(timeout=SEARCH_VIEW_TIMEOUT)
        self.actions = actions
        self.manager = manager
        self.guild_id = guild_id
        self.voice_channel_id = voice_channel_id
        self.panel_view = panel_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        value = str(self.query).strip()
        if not value:
            await _send_ephemeral(interaction, "Vui lòng nhập tên bài hát hoặc URL.")
            return
        if self.panel_view is not None:
            allowed = await self.panel_view.ensure_access(
                interaction,
                connect_if_missing=True,
            )
        else:
            allowed = await self.actions.ui_ensure_panel_access(
                interaction,
                self.guild_id,
                self.voice_channel_id,
                connect_if_missing=True,
            )
        if not allowed:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await self.actions.ui_add_input(
            interaction,
            self.guild_id,
            self.voice_channel_id,
            value,
        )
        if result.results:
            view = SearchResultView(
                self.actions,
                self.manager,
                self.guild_id,
                self.voice_channel_id,
                interaction.user.id,
                result.results,
                panel_view=self.panel_view,
            )
            message = await interaction.followup.send(
                result.message or "Chọn nút số tương ứng để thêm vào hàng đợi:",
                view=view,
                embed=view.render_embed(),
                ephemeral=True,
                wait=True,
            )
            view.message = message
        else:
            await interaction.followup.send(
                result.message or "Không tìm thấy kết quả.",
                ephemeral=True,
            )
        await self.manager.refresh(self.guild_id)


class JumpModal(discord.ui.Modal, title="Tua đến"):
    timestamp = discord.ui.TextInput(
        label="Thời điểm (HH:MM:SS)",
        placeholder="00:01:30",
        required=True,
        min_length=8,
        max_length=8,
    )

    def __init__(self, view: MusicPanelView) -> None:
        super().__init__(timeout=SEARCH_VIEW_TIMEOUT)
        self.panel_view = view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        offset = parse_jump_timestamp(str(self.timestamp).strip())
        if offset is None:
            await _send_ephemeral(interaction, "Thời gian không hợp lệ. Dùng định dạng HH:MM:SS.")
            return
        view = self.panel_view
        if not await view.ensure_access(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        message = await view.actions.ui_jump(
            interaction,
            view.guild_id,
            view.voice_channel_id,
            offset,
        )
        await interaction.followup.send(message, ephemeral=True)
        await view.manager.refresh(view.guild_id)


class AudioSettingsModal(discord.ui.Modal, title="Âm lượng và ngôn ngữ"):
    music_volume = discord.ui.TextInput(
        label="Âm lượng nhạc (%)",
        placeholder="0–200; ví dụ: 70",
        required=True,
        max_length=16,
    )
    duck_level = discord.ui.TextInput(
        label="Âm lượng nhạc khi TTS (%)",
        placeholder="0–100; 20 nghĩa là còn 20%",
        required=True,
        max_length=16,
    )
    tts_language = discord.ui.TextInput(
        label="Ngôn ngữ TTS",
        placeholder="Ví dụ: vi, en, ja, ko",
        required=True,
        max_length=20,
    )
    panel_bump_minutes = discord.ui.TextInput(
        label="Đưa bảng lên lại (phút)",
        placeholder="0 = tắt; hoặc nhập từ 1 đến 1440",
        required=True,
        max_length=4,
    )

    def __init__(
        self,
        view: MusicPanelView,
        settings: GuildAudioSettings,
        *,
        tts_available: bool = True,
        panel_bump_minutes: int = 0,
    ) -> None:
        super().__init__(timeout=SEARCH_VIEW_TIMEOUT)
        self.panel_view = view
        self.current_settings = settings
        self.tts_available = tts_available
        self.music_volume.default = _format_percentage(settings.music_volume)
        self.duck_level.default = _format_percentage(settings.duck_level)
        self.tts_language.default = settings.tts_language
        self.panel_bump_minutes.default = str(panel_bump_minutes)
        if not tts_available:
            self.remove_item(self.duck_level)
            self.remove_item(self.tts_language)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        view = self.panel_view
        if not await view.ensure_access(interaction, connect_if_missing=True):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            panel_bump_minutes = parse_panel_bump_interval(
                str(self.panel_bump_minutes)
            )
            if self.tts_available:
                parsed = parse_audio_settings(
                    str(self.music_volume),
                    str(self.duck_level),
                    str(self.tts_language),
                    format_name_announce(self.current_settings.name_announce),
                )
                # The on/off buttons own these flags. The form must not reset them.
                settings = replace(
                    parsed,
                    announce_join=self.current_settings.announce_join,
                    announce_leave=self.current_settings.announce_leave,
                    announce_deafen=self.current_settings.announce_deafen,
                    announce_mute=self.current_settings.announce_mute,
                )
            else:
                settings = replace(
                    self.current_settings,
                    music_volume=_parse_percentage(
                        str(self.music_volume),
                        maximum=200.0,
                        error="Âm lượng nhạc phải là số từ 0 đến 200.",
                    ),
                )
        except AudioSettingsValidationError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        message = await view.actions.ui_update_audio_settings(
            interaction,
            view.guild_id,
            view.voice_channel_id,
            settings,
            panel_bump_minutes,
        )
        await interaction.followup.send(message, ephemeral=True)
        await view.manager.refresh(view.guild_id)


class QueuePaginatorView(_RequesterView):
    """Requester-only pages of waiting tracks, with shuffle/remove/move."""

    def __init__(
        self,
        requester_id: int,
        queued: Sequence[QueuedTrack],
        *,
        panel_view: MusicPanelView | None = None,
    ) -> None:
        super().__init__(requester_id, timeout=SEARCH_VIEW_TIMEOUT)
        self.queued = tuple(queued)
        self.panel_view = panel_view
        self.page = 0
        self._sync_buttons()

    @property
    def page_count(self) -> int:
        return max(1, (len(self.queued) + QUEUE_PAGE_SIZE - 1) // QUEUE_PAGE_SIZE)

    def render_embed(self) -> discord.Embed:
        start = self.page * QUEUE_PAGE_SIZE
        entries = self.queued[start : start + QUEUE_PAGE_SIZE]
        description = "\n".join(
            _track_line(track, start + index)
            for index, track in enumerate(entries, 1)
        ) or "Hàng đợi trống."
        embed = discord.Embed(
            title="Hàng đợi nhạc",
            description=description,
            color=discord.Color.blurple(),
        )
        embed.set_footer(text=f"Trang {self.page + 1}/{self.page_count} · {len(self.queued)} bài")
        return embed

    def _sync_buttons(self) -> None:
        self.previous_page.disabled = self.page <= 0
        self.next_page.disabled = self.page >= self.page_count - 1
        can_edit = self.panel_view is not None and bool(self.queued)
        self.shuffle_tracks.disabled = not can_edit
        self.remove_track.disabled = not can_edit
        self.move_track.disabled = not can_edit

    async def _refresh_from_snapshot(self, interaction: discord.Interaction) -> None:
        view = self.panel_view
        if view is None:
            return
        snapshot = view.actions.ui_snapshot(view.guild_id)
        self.queued = snapshot.queued if snapshot is not None else ()
        self.page = min(self.page, self.page_count - 1)
        self._sync_buttons()
        with contextlib.suppress(discord.HTTPException):
            await interaction.edit_original_response(
                embed=self.render_embed(), view=self,
            )
        await view.manager.refresh(view.guild_id)

    @discord.ui.button(label="Trước", emoji="◀️", style=discord.ButtonStyle.secondary, row=0)
    async def previous_page(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.page = max(0, self.page - 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.render_embed(), view=self)

    @discord.ui.button(label="Sau", emoji="▶️", style=discord.ButtonStyle.secondary, row=0)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page = min(self.page_count - 1, self.page + 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.render_embed(), view=self)

    @discord.ui.button(label="Xáo trộn", emoji="🔀", style=discord.ButtonStyle.secondary, row=1)
    async def shuffle_tracks(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        view = self.panel_view
        if view is None or not await view.ensure_access(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        message = await view.actions.ui_shuffle_queue(
            interaction, view.guild_id, view.voice_channel_id,
        )
        await self._refresh_from_snapshot(interaction)
        await interaction.followup.send(message, ephemeral=True)

    @discord.ui.button(label="Xóa bài", emoji="🗑️", style=discord.ButtonStyle.danger, row=1)
    async def remove_track(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if self.panel_view is None:
            return
        await interaction.response.send_modal(QueueEditModal(self, "remove"))

    @discord.ui.button(label="Đổi chỗ", emoji="↕️", style=discord.ButtonStyle.secondary, row=1)
    async def move_track(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if self.panel_view is None:
            return
        await interaction.response.send_modal(QueueEditModal(self, "move"))


class QueueEditModal(discord.ui.Modal):
    """1-based waiting-track index editor."""

    position = discord.ui.TextInput(label="Số thứ tự bài chờ", max_length=4)
    destination = discord.ui.TextInput(label="Vị trí mới", max_length=4)

    def __init__(self, queue_view: QueuePaginatorView, action: str) -> None:
        super().__init__(
            title="Xóa bài chờ" if action == "remove" else "Đổi chỗ bài chờ",
            timeout=SEARCH_VIEW_TIMEOUT,
        )
        self.queue_view = queue_view
        self.expected_queue = queue_view.queued
        self.action = action
        if action == "remove":
            self.remove_item(self.destination)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        view = self.queue_view.panel_view
        if view is None or not await view.ensure_access(interaction):
            return
        try:
            position = int(str(self.position).strip())
            destination = (
                int(str(self.destination).strip()) if self.action == "move" else 0
            )
        except ValueError:
            await _send_ephemeral(interaction, "Số thứ tự phải là số nguyên.")
            return
        await interaction.response.defer(ephemeral=True)
        if self.action == "remove":
            message = await view.actions.ui_remove_queued(
                interaction, view.guild_id, view.voice_channel_id, position,
                expected_queue=self.expected_queue,
            )
        else:
            message = await view.actions.ui_move_queued(
                interaction, view.guild_id, view.voice_channel_id, position, destination,
                expected_queue=self.expected_queue,
            )
        await self.queue_view._refresh_from_snapshot(interaction)
        await interaction.followup.send(message, ephemeral=True)


class ClearQueueConfirmation(_RequesterView):
    """Short-lived confirmation before clearing waiting tracks."""

    def __init__(self, panel_view: MusicPanelView, requester_id: int) -> None:
        super().__init__(requester_id, timeout=CLEAR_CONFIRM_TIMEOUT)
        self.panel_view = panel_view
        snapshot = panel_view.actions.ui_snapshot(panel_view.guild_id)
        self.expected_queue = snapshot.queued if snapshot is not None else ()
        self._decision_lock = asyncio.Lock()
        self._decided = False

    async def _claim(self) -> bool:
        async with self._decision_lock:
            if self._decided:
                return False
            self._decided = True
            return True

    @discord.ui.button(label="Xóa hàng đợi", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        view = self.panel_view
        if not await view.ensure_access(interaction):
            return
        if not await self._claim():
            await _send_ephemeral(interaction, "Xác nhận này đã được sử dụng.")
            return
        self.stop()
        _disable(self)
        await interaction.response.defer(ephemeral=True)
        message = await view.actions.ui_clear_queue(
            interaction, view.guild_id, view.voice_channel_id,
            expected_queue=self.expected_queue,
        )
        with contextlib.suppress(discord.HTTPException):
            await interaction.edit_original_response(view=self)
        await interaction.followup.send(message, ephemeral=True)
        await view.manager.refresh(view.guild_id)

    @discord.ui.button(label="Hủy", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._claim():
            await _send_ephemeral(interaction, "Xác nhận này đã được sử dụng.")
            return
        self.stop()
        _disable(self)
        await interaction.response.edit_message(content="Đã hủy.", view=self)


def _toggle_label(title: str, enabled: bool) -> str:
    return f"{title}: {_on_off(enabled)}"


def chat_reading_at_click(interaction: discord.Interaction) -> bool | None:
    """Read the clicked button from Discord's snapshot, even during a refresh."""
    data = getattr(interaction, "data", None)
    if not isinstance(data, dict) or not data.get("custom_id"):
        return None
    if interaction.message is None:
        return None
    for row in interaction.message.components:
        for component in getattr(row, "children", ()):
            if getattr(component, "custom_id", None) == data["custom_id"]:
                if component.style == discord.ButtonStyle.success:
                    return True
                if component.style == discord.ButtonStyle.secondary:
                    return False
    return None


class AudioSettingsMenuView(_RequesterView):
    """Private on/off controls opened from the music panel."""

    def __init__(self, panel: MusicPanelView, requester_id: int) -> None:
        super().__init__(requester_id, timeout=SEARCH_VIEW_TIMEOUT)
        self.panel = panel
        self._edit_lock = asyncio.Lock()
        self._rendered_settings: tuple[GuildAudioSettings, bool, bool, bool] | None = None
        self.sync()

    def sync(self) -> bool:
        actions = self.panel.actions
        guild_id = self.panel.guild_id
        settings = actions.ui_audio_settings(guild_id)
        tts_available = actions.ui_tts_available()
        title_reading = actions.ui_title_reading_enabled(guild_id)
        chat_reading = actions.ui_chat_reading_enabled(guild_id)
        state = (settings, tts_available, title_reading, chat_reading)
        if self._rendered_settings == state:
            return False
        self._rendered_settings = state
        self._set_toggle(
            self.read_song_title,
            "Đọc tên bài hát",
            title_reading,
            tts_available,
        )
        self._set_toggle(
            self.read_chat,
            "Đọc tin nhắn",
            chat_reading,
            tts_available,
        )
        self._set_toggle(
            self.read_sender_name,
            "Đọc tên người gửi",
            settings.name_announce,
            tts_available,
        )
        self._set_toggle(
            self.announce_join,
            "Thông báo người tham gia",
            settings.announce_join,
            tts_available,
        )
        self._set_toggle(
            self.announce_leave,
            "Thông báo người rời đi",
            settings.announce_leave,
            tts_available,
        )
        self._set_toggle(
            self.announce_deafen,
            "Thông báo tắt âm",
            settings.announce_deafen,
            tts_available,
        )
        self._set_toggle(
            self.announce_mute,
            "Thông báo tắt mic",
            settings.announce_mute,
            tts_available,
        )
        return True

    async def refresh(self) -> None:
        """Keep an open menu current when a command or another member changes it."""
        async with self._edit_lock:
            if self.message is None or self.is_finished() or self.panel.is_finished():
                return
            if not self.sync():
                return
            try:
                # A previous confirmation can now contradict the button labels.
                await self.message.edit(content=None, embed=self.render_embed(), view=self)
            except (discord.NotFound, discord.Forbidden):
                self.stop()
            except (discord.HTTPException, OSError):
                self._rendered_settings = None
                log.warning(
                    "Could not refresh audio settings in guild %s", self.panel.guild_id
                )

    @staticmethod
    def _set_toggle(
        button: discord.ui.Button,
        title: str,
        enabled: bool,
        tts_available: bool,
    ) -> None:
        enabled = enabled and tts_available
        button.label = _toggle_label(title, enabled)
        button.style = (
            discord.ButtonStyle.success
            if enabled
            else discord.ButtonStyle.secondary
        )
        button.disabled = not tts_available

    def render_embed(self) -> discord.Embed:
        if not self.panel.actions.ui_tts_available():
            return discord.Embed(
                title="Cài đặt âm thanh",
                description=(
                    "TTS đang bị tắt. Bạn vẫn có thể chỉnh âm lượng nhạc "
                    "và thời gian tự đưa bảng lên."
                ),
                color=discord.Color.blurple(),
            )
        return discord.Embed(
            title="Cài đặt âm thanh",
            description=(
                "Bấm một nút để bật hoặc tắt. Cài đặt dùng chung cho máy chủ "
                "và mất khi bot khởi động lại.\n"
                "Tham gia đọc `Tên đã tham gia`. Rời đi đọc `Tên đã rời đi`. "
                "Tự tắt âm đọc `Tên đã tắt âm` hoặc `Tên đã bật âm`. "
                "Server deafen đọc `Tên đã bị đấm thủng lỗ tai`. "
                "Tự tắt mic đọc `Tên đã tắt mic` hoặc `Tên đã bật mic`. "
                "Server mute đọc `Tên đã bị nhét giẻ vào mồm`. "
                "Âm và mic cùng nguồn đổi cùng lúc thì chỉ đọc câu âm."
            ),
            color=discord.Color.blurple(),
        )

    async def _toggle(
        self,
        interaction: discord.Interaction,
        action: str,
        *,
        kind: str | None = None,
    ) -> None:
        panel = self.panel
        if not await panel.ensure_access(interaction, connect_if_missing=True):
            return
        await interaction.response.defer()
        if kind is None:
            message = await getattr(panel.actions, action)(
                interaction,
                panel.guild_id,
                panel.voice_channel_id,
            )
        else:
            message = await panel.actions.ui_toggle_voice_notice(
                interaction,
                panel.guild_id,
                panel.voice_channel_id,
                kind,
            )
        async with self._edit_lock:
            self.sync()
            await interaction.edit_original_response(
                content=message,
                embed=self.render_embed(),
                view=self,
            )
        await panel.manager.refresh(panel.guild_id)

    @discord.ui.button(label="Đọc tên bài hát: Bật", style=discord.ButtonStyle.success, row=0)
    async def read_song_title(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self._toggle(interaction, "ui_toggle_title_reading")

    @discord.ui.button(label="Đọc tin nhắn: Tắt", style=discord.ButtonStyle.secondary, row=0)
    async def read_chat(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self._toggle(interaction, "ui_toggle_chat_reading")

    @discord.ui.button(
        label="Đọc tên người gửi: Tắt",
        style=discord.ButtonStyle.secondary,
        row=0,
    )
    async def read_sender_name(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self._toggle(interaction, "ui_toggle_voice_notice", kind="name")

    @discord.ui.button(
        label="Thông báo người tham gia: Bật",
        style=discord.ButtonStyle.success,
        row=1,
    )
    async def announce_join(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self._toggle(interaction, "ui_toggle_voice_notice", kind="join")

    @discord.ui.button(
        label="Thông báo người rời đi: Tắt",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def announce_leave(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self._toggle(interaction, "ui_toggle_voice_notice", kind="leave")

    @discord.ui.button(
        label="Thông báo tắt âm: Tắt",
        style=discord.ButtonStyle.secondary,
        row=2,
    )
    async def announce_deafen(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self._toggle(interaction, "ui_toggle_voice_notice", kind="deafen")

    @discord.ui.button(
        label="Thông báo tắt mic: Tắt",
        style=discord.ButtonStyle.secondary,
        row=2,
    )
    async def announce_mute(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self._toggle(interaction, "ui_toggle_voice_notice", kind="mute")

    @discord.ui.button(
        label="Âm lượng",
        emoji="🎚️",
        style=discord.ButtonStyle.secondary,
        row=3,
    )
    async def open_volume_form(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        panel = self.panel
        if not await panel.ensure_access(interaction, connect_if_missing=True):
            return
        await interaction.response.send_modal(
            AudioSettingsModal(
                panel,
                panel.actions.ui_audio_settings(panel.guild_id),
                tts_available=panel.actions.ui_tts_available(),
                panel_bump_minutes=panel.manager.bump_interval_minutes(
                    panel.guild_id
                ),
            )
        )


class MusicPanelView(discord.ui.View):
    """Public, process-lifetime controls shared by one bound voice room."""

    def __init__(
        self,
        actions: MusicUIActions,
        manager: MusicPanelManager,
        guild_id: int,
        voice_channel_id: int,
        snapshot: PlayerSnapshot | None = None,
    ) -> None:
        super().__init__(timeout=None)
        self.actions = actions
        self.manager = manager
        self.guild_id = guild_id
        self.voice_channel_id = voice_channel_id
        self._registered = False
        self._settings_menus: weakref.WeakSet[AudioSettingsMenuView] = weakref.WeakSet()
        self.sync(snapshot)

    async def refresh_settings_menus(self) -> None:
        if self._settings_menus:
            await asyncio.gather(*(menu.refresh() for menu in self._settings_menus))

    def sync(self, snapshot: PlayerSnapshot | None) -> None:
        state = snapshot.state if snapshot is not None else PlaybackState.IDLE
        has_current = snapshot is not None and snapshot.current is not None
        active = has_current and state in {PlaybackState.PLAYING, PlaybackState.PAUSED}
        waiting = len(snapshot.queued) if snapshot is not None else 0
        self.pause_resume.label = "Tiếp tục" if state is PlaybackState.PAUSED else "Tạm dừng"
        self.pause_resume.emoji = "▶️" if state is PlaybackState.PAUSED else "⏸️"
        self.pause_resume.disabled = not active
        # A resolving item is still the current track; let users skip a slow or
        # unavailable extraction without clearing the rest of the queue.
        self.next_track.disabled = not has_current
        self.previous_track.disabled = not (
            snapshot is not None and snapshot.can_previous
        )
        looping = snapshot is not None and (snapshot.loop_current or snapshot.loop_queue)
        self.loop_track.disabled = not active
        self.loop_track.style = (
            discord.ButtonStyle.primary if looping else discord.ButtonStyle.secondary
        )
        if snapshot is not None and snapshot.loop_queue:
            self.loop_track.label = "Lặp hàng"
        elif snapshot is not None and snapshot.loop_current:
            self.loop_track.label = "Lặp bài"
        else:
            self.loop_track.label = "Lặp"
        self.jump_track.disabled = not active
        self.show_queue.disabled = waiting == 0
        self.clear_queue.disabled = waiting == 0
        self.stop_music.disabled = not has_current and waiting == 0 and state is PlaybackState.IDLE
        title_reading = self.actions.ui_title_reading_enabled(self.guild_id)
        self.toggle_title_reading.label = (
            f"Đọc tên bài: {'Bật' if title_reading else 'Tắt'}"
        )
        self.toggle_title_reading.style = (
            discord.ButtonStyle.success
            if title_reading
            else discord.ButtonStyle.secondary
        )
        self.toggle_title_reading.disabled = not self.actions.ui_tts_available()
        chat_reading = self.actions.ui_chat_reading_enabled(self.guild_id)
        self.toggle_chat_reading.label = (
            f"Đọc tin nhắn: {'Bật' if chat_reading else 'Tắt'}"
        )
        self.toggle_chat_reading.style = (
            discord.ButtonStyle.success
            if chat_reading
            else discord.ButtonStyle.secondary
        )
        self.toggle_chat_reading.disabled = not self.actions.ui_tts_available()
        self.leave_voice.disabled = not self.actions.ui_voice_connected(self.guild_id)

    async def ensure_access(
        self,
        interaction: discord.Interaction,
        *,
        connect_if_missing: bool = False,
    ) -> bool:
        if self._registered:
            record = self.manager.get(self.guild_id)
            if record is None or record.view is not self:
                await _send_ephemeral(
                    interaction,
                    "Bảng điều khiển này đã được thay thế hoặc xóa.",
                )
                return False
        # Interaction.extras is the supported per-interaction scratch mapping.
        # The Cog revalidates this exact panel identity under its guild mutation
        # lock after any modal/search/network delay.
        interaction.extras[PANEL_INTERACTION_TOKEN] = self
        return await self.actions.ui_ensure_panel_access(
            interaction,
            self.guild_id,
            self.voice_channel_id,
            connect_if_missing=connect_if_missing,
        )

    async def _run(
        self,
        interaction: discord.Interaction,
        action: str,
        *,
        connect_if_missing: bool = False,
    ) -> None:
        if not await self.ensure_access(
            interaction,
            connect_if_missing=connect_if_missing,
        ):
            return
        await interaction.response.defer(ephemeral=True)
        message = await getattr(self.actions, f"ui_{action}")(
            interaction, self.guild_id, self.voice_channel_id
        )
        await interaction.followup.send(message, ephemeral=True)
        await self.manager.refresh(self.guild_id)

    @discord.ui.button(label="Tìm bài", emoji="🔎", style=discord.ButtonStyle.success, row=0)
    async def add_music(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self.ensure_access(interaction, connect_if_missing=True):
            return
        await interaction.response.send_modal(
            AddMusicModal(
                self.actions,
                self.manager,
                self.guild_id,
                self.voice_channel_id,
                panel_view=self,
            )
        )

    @discord.ui.button(label="Tạm dừng", emoji="⏸️", style=discord.ButtonStyle.secondary, row=0)
    async def pause_resume(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        state = self.actions.ui_snapshot(self.guild_id)
        action = "resume" if state is not None and state.state is PlaybackState.PAUSED else "pause"
        await self._run(interaction, action)

    @discord.ui.button(label="Trước", emoji="⏮️", style=discord.ButtonStyle.secondary, row=0)
    async def previous_track(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._run(interaction, "previous")

    @discord.ui.button(label="Bài tiếp", emoji="⏭️", style=discord.ButtonStyle.secondary, row=0)
    async def next_track(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, "skip")

    @discord.ui.button(label="Lặp", emoji="🔁", style=discord.ButtonStyle.secondary, row=0)
    async def loop_track(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, "toggle_loop")

    @discord.ui.button(label="Tua đến", emoji="⏩", style=discord.ButtonStyle.secondary, row=1)
    async def jump_track(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self.ensure_access(interaction):
            return
        await interaction.response.send_modal(JumpModal(self))

    @discord.ui.button(label="Hàng đợi", emoji="📋", style=discord.ButtonStyle.secondary, row=1)
    async def show_queue(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self.ensure_access(interaction):
            return
        snapshot = self.actions.ui_snapshot(self.guild_id)
        queued = snapshot.queued if snapshot is not None else ()
        view = QueuePaginatorView(
            interaction.user.id, queued, panel_view=self,
        )
        message = await _send_ephemeral(
            interaction,
            "Hàng đợi hiện tại:",
            view=view,
            embed=view.render_embed(),
        )
        view.message = message

    @discord.ui.button(label="Xóa hàng đợi", emoji="🗑️", style=discord.ButtonStyle.danger, row=1)
    async def clear_queue(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self.ensure_access(interaction):
            return
        view = ClearQueueConfirmation(self, interaction.user.id)
        await interaction.response.send_message(
            "Xóa toàn bộ bài đang chờ? Bài hiện tại vẫn tiếp tục phát.",
            view=view,
            ephemeral=True,
        )
        with contextlib.suppress(discord.HTTPException, AttributeError):
            view.message = await interaction.original_response()

    @discord.ui.button(label="Dừng", emoji="⏹️", style=discord.ButtonStyle.danger, row=1)
    async def stop_music(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, "stop")

    @discord.ui.button(
        label="Đọc tên bài: Bật",
        emoji="🔈",
        style=discord.ButtonStyle.success,
        row=2,
    )
    async def toggle_title_reading(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self._run(
            interaction,
            "toggle_title_reading",
            connect_if_missing=True,
        )

    @discord.ui.button(
        label="Đọc tin nhắn: Tắt",
        emoji="💬",
        style=discord.ButtonStyle.secondary,
        row=2,
    )
    async def toggle_chat_reading(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self._run(
            interaction,
            "toggle_chat_reading",
            connect_if_missing=True,
        )

    @discord.ui.button(
        label="Cài đặt âm thanh",
        emoji="⚙️",
        style=discord.ButtonStyle.secondary,
        row=2,
    )
    async def audio_settings(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if not await self.ensure_access(interaction, connect_if_missing=True):
            return
        view = AudioSettingsMenuView(self, interaction.user.id)
        message = await _send_ephemeral(
            interaction,
            "Bật hoặc tắt một mục bên dưới.",
            view=view,
            embed=view.render_embed(),
        )
        view.message = message
        self._settings_menus.add(view)
        # The session can change while Discord is sending the menu.
        await view.refresh()

    @discord.ui.button(
        label="Rời",
        emoji="🚪",
        style=discord.ButtonStyle.danger,
        row=2,
    )
    async def leave_voice(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self._run(interaction, "leave")

    @discord.ui.button(
        label="Bảng âm thanh",
        emoji="🔊",
        style=discord.ButtonStyle.secondary,
        row=3,
    )
    async def open_soundboard(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if not await self.ensure_access(interaction, connect_if_missing=True):
            return
        await interaction.response.defer(ephemeral=True)
        from .soundboard_ui import SoundboardView

        try:
            entries = await self.actions.ui_list_soundboard(self.guild_id)
        except Exception:
            log.exception(
                "Could not list soundboard clips in guild %s",
                self.guild_id,
            )
            await interaction.followup.send(
                "Không tải được bảng âm thanh. Hãy thử lại.",
                ephemeral=True,
            )
            return
        view = SoundboardView(
            self.actions,
            self.guild_id,
            self.voice_channel_id,
            entries,
            panel_view=self,
        )
        message = await interaction.followup.send(
            embed=view.render_embed(),
            view=view,
            ephemeral=True,
            wait=True,
        )
        view.message = message

    @discord.ui.button(
        label="Trợ giúp",
        emoji="❓",
        style=discord.ButtonStyle.secondary,
        row=3,
    )
    async def show_help(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        # Help is documentation, not a room control. Anyone who can see the
        # panel may open it, including members who are not in the voice channel.
        prefix = normalize_help_prefix(getattr(self.manager, "command_prefix", None))
        view = HelpMenuView(interaction.user.id, prefix)
        message = await _send_ephemeral(
            interaction,
            "Chọn một chủ đề bên dưới.",
            view=view,
            embed=view.render_embed(),
        )
        view.message = message

    @discord.ui.button(label="Danh sách phát", emoji="🎵", row=3)
    async def open_playlists(
        self, interaction: discord.Interaction, button: discord.ui.Button,
    ) -> None:
        if not await self.ensure_access(interaction, connect_if_missing=True):
            return
        await interaction.response.defer(ephemeral=True)
        from .playlist_ui import open_playlist_picker

        await open_playlist_picker(
            self.actions, interaction, self.guild_id, panel_view=self,
        )


@dataclass(slots=True)
class MusicPanelRecord:
    guild_id: int
    voice_channel_id: int
    destination: discord.abc.Messageable
    message: discord.Message
    view: MusicPanelView
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    version: int = 0
    applied_version: int = 0
    pending_snapshot: PlayerSnapshot | None = None


class MusicPanelRegistry:
    """In-memory registry containing at most one panel per guild."""

    def __init__(self) -> None:
        self._records: dict[int, MusicPanelRecord] = {}

    def get(self, guild_id: int) -> MusicPanelRecord | None:
        return self._records.get(guild_id)

    def put(self, record: MusicPanelRecord) -> MusicPanelRecord | None:
        previous = self._records.get(record.guild_id)
        self._records[record.guild_id] = record
        return previous

    def pop(self, guild_id: int) -> MusicPanelRecord | None:
        return self._records.pop(guild_id, None)

    def pop_if(self, guild_id: int, record: MusicPanelRecord) -> bool:
        if self._records.get(guild_id) is not record:
            return False
        self._records.pop(guild_id, None)
        return True

    def values(self) -> tuple[MusicPanelRecord, ...]:
        return tuple(self._records.values())


class MusicPanelManager:
    """Posts, refreshes, coalesces, and retires guild music panels."""

    def __init__(
        self,
        actions: MusicUIActions,
        *,
        registry: MusicPanelRegistry | None = None,
        command_prefix: str = "!tfd ",
    ) -> None:
        self.actions = actions
        self.registry = registry or MusicPanelRegistry()
        self.command_prefix = command_prefix
        self._post_locks: dict[int, asyncio.Lock] = {}
        self._refresh_tasks: set[asyncio.Task[None]] = set()
        self._bump_intervals: dict[int, int] = {}
        self._bump_tasks: dict[int, asyncio.Task[None]] = {}
        self._bump_wakeups: dict[int, asyncio.Event] = {}
        self._bump_versions: dict[int, int] = {}
        self._closing = False

    def get(self, guild_id: int) -> MusicPanelRecord | None:
        return self.registry.get(guild_id)

    def _panel_embed(
        self, guild_id: int, voice_channel_id: int, snapshot: PlayerSnapshot | None,
    ) -> discord.Embed:
        return build_music_embed(
            voice_channel_id,
            snapshot,
            self.actions.ui_audio_settings(guild_id),
            self.bump_interval_minutes(guild_id),
            tts_available=self.actions.ui_tts_available(),
        )

    def bump_interval_minutes(self, guild_id: int) -> int:
        """Return the process-lifetime repost interval; zero means disabled."""
        return self._bump_intervals.get(guild_id, 0)

    def set_bump_interval_minutes(self, guild_id: int, minutes: int) -> int:
        """Store a validated interval and restart this guild's timer."""
        if isinstance(minutes, bool) or not isinstance(minutes, int):
            raise TypeError("panel bump interval must be an integer")
        if minutes != 0 and not (
            MIN_PANEL_BUMP_MINUTES <= minutes <= MAX_PANEL_BUMP_MINUTES
        ):
            raise ValueError("panel bump interval is outside the supported range")
        self._bump_intervals[guild_id] = minutes
        self._reschedule_bump(guild_id)
        return minutes

    async def post_panel(
        self,
        destination: discord.abc.Messageable,
        guild_id: int,
        voice_channel_id: int,
    ) -> discord.Message:
        lock = self._post_locks.setdefault(guild_id, asyncio.Lock())
        async with lock:
            snapshot = self.actions.ui_snapshot(guild_id)
            view = MusicPanelView(self.actions, self, guild_id, voice_channel_id, snapshot)
            try:
                message = await destination.send(
                    embed=self._panel_embed(guild_id, voice_channel_id, snapshot),
                    view=view,
                )
            except discord.HTTPException:
                view.stop()
                raise
            record = MusicPanelRecord(
                guild_id,
                voice_channel_id,
                destination,
                message,
                view,
                pending_snapshot=snapshot,
            )
            view._registered = True
            old = self.registry.put(record)
            if old is not None:
                await self._disable_record(old)
            # Player events during the send went to the previous panel.
            fresh_snapshot = self.actions.ui_snapshot(guild_id)
            if fresh_snapshot != snapshot:
                await self.refresh(guild_id, fresh_snapshot)
        self._reschedule_bump(guild_id)
        return message

    async def bump_panel(
        self,
        guild_id: int,
        *,
        expected_record: MusicPanelRecord | None = None,
        expected_version: int | None = None,
    ) -> bool:
        """Repost the current panel at the bottom and remove the old message."""
        lock = self._post_locks.setdefault(guild_id, asyncio.Lock())
        async with lock:
            old = self.registry.get(guild_id)
            if (
                self._closing
                or old is None
                or (expected_record is not None and old is not expected_record)
                or (
                    expected_version is not None
                    and self._bump_versions.get(guild_id, 0)
                    != expected_version
                )
                or self.actions.ui_voice_channel_id(guild_id)
                != old.voice_channel_id
            ):
                return False

            snapshot = self.actions.ui_snapshot(guild_id)
            view = MusicPanelView(
                self.actions,
                self,
                guild_id,
                old.voice_channel_id,
                snapshot,
            )
            try:
                message = await old.destination.send(
                    embed=self._panel_embed(guild_id, old.voice_channel_id, snapshot),
                    view=view,
                )
            except (discord.Forbidden, discord.HTTPException):
                log.warning("Could not bump music panel in guild %s", guild_id)
                view.stop()
                return False

            replacement = MusicPanelRecord(
                guild_id,
                old.voice_channel_id,
                old.destination,
                message,
                view,
                pending_snapshot=snapshot,
            )
            # The old message may have been deleted while Discord was handling
            # the send. Never register an orphaned replacement in that case.
            if self.registry.get(guild_id) is not old:
                await self._delete_record(replacement)
                return False

            view._registered = True
            self.registry.put(replacement)
            await self._delete_record(old)

            # Preserve state changes that arrived while the new message send
            # was in flight, just as the initial panel-post path does.
            # Refresh unconditionally: buttons and the embed also depend on
            # TTS/session/audio settings that can change without changing the
            # player snapshot while Discord is sending the new message.
            await self.refresh(guild_id, self.actions.ui_snapshot(guild_id))
            return self.registry.get(guild_id) is replacement

    def _reschedule_bump(self, guild_id: int) -> None:
        self._bump_versions[guild_id] = self._bump_versions.get(guild_id, 0) + 1
        wakeup = self._bump_wakeups.setdefault(guild_id, asyncio.Event())
        wakeup.set()
        previous = self._bump_tasks.get(guild_id)
        if (
            self._closing
            or self.bump_interval_minutes(guild_id) == 0
            or self.registry.get(guild_id) is None
            or (previous is not None and not previous.done())
        ):
            return
        task = asyncio.create_task(self._bump_loop(guild_id))
        self._bump_tasks[guild_id] = task
        task.add_done_callback(
            lambda completed, target=guild_id: self._finish_bump_task(
                target,
                completed,
            )
        )

    def _finish_bump_task(
        self,
        guild_id: int,
        task: asyncio.Task[None],
    ) -> None:
        if self._bump_tasks.get(guild_id) is task:
            self._bump_tasks.pop(guild_id, None)
            self._bump_wakeups.pop(guild_id, None)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            log.error(
                "Automatic music-panel bump failed in guild %s",
                guild_id,
                exc_info=error,
            )

    async def _bump_loop(self, guild_id: int) -> None:
        while not self._closing:
            minutes = self.bump_interval_minutes(guild_id)
            record = self.registry.get(guild_id)
            if minutes == 0 or record is None:
                return
            version = self._bump_versions.get(guild_id, 0)
            wakeup = self._bump_wakeups.setdefault(guild_id, asyncio.Event())
            wakeup.clear()
            try:
                await asyncio.wait_for(
                    wakeup.wait(),
                    timeout=minutes * 60,
                )
            except TimeoutError:
                pass
            else:
                # A settings change or fresh manual panel restarts the full
                # countdown without cancelling an in-flight Discord send.
                continue
            if self._closing or self.registry.get(guild_id) is None:
                return
            # A disconnected panel remains usable for reconnection, but it
            # should not keep posting messages while its room is inactive.
            current_record = self.registry.get(guild_id)
            if (
                current_record is None
                or self.actions.ui_voice_channel_id(guild_id)
                != current_record.voice_channel_id
            ):
                continue
            await self.bump_panel(
                guild_id,
                expected_record=record,
                expected_version=version,
            )

    async def on_player_state_change(
        self,
        guild_id: int,
        _snapshot: PlayerSnapshot,
    ) -> None:
        """Queue a coalesced panel edit without delaying audio playback."""
        if not self._closing:
            # Fetch at task execution time. A scheduled callback from a closed
            # player must never overwrite the state of its replacement.
            self.request_refresh(guild_id)

    async def refresh(
        self,
        guild_id: int,
        snapshot: PlayerSnapshot | None = None,
    ) -> None:
        """Player-listener-compatible refresh with serialized/coalesced edits."""
        record = self.registry.get(guild_id)
        if record is None:
            return
        record.pending_snapshot = (
            snapshot if snapshot is not None else self.actions.ui_snapshot(guild_id)
        )
        record.version += 1
        async with record.lock:
            while record.applied_version < record.version:
                if self.registry.get(guild_id) is not record:
                    return
                target_version = record.version
                current_snapshot = record.pending_snapshot
                record.view.sync(current_snapshot)
                try:
                    await record.message.edit(
                        embed=self._panel_embed(
                            guild_id, record.voice_channel_id, current_snapshot,
                        ),
                        view=record.view,
                    )
                except (discord.NotFound, discord.Forbidden):
                    if self.registry.pop_if(guild_id, record):
                        self._cancel_bump(guild_id)
                    record.view.stop()
                    return
                except discord.HTTPException:
                    log.warning("Could not refresh music panel in guild %s", guild_id)
                    if self.registry.pop_if(guild_id, record):
                        self._cancel_bump(guild_id)
                    record.view.stop()
                    return
                record.applied_version = target_version
                await record.view.refresh_settings_menus()

    def request_refresh(
        self,
        guild_id: int,
        snapshot: PlayerSnapshot | None = None,
    ) -> asyncio.Task[None]:
        """Schedule a refresh from synchronous lifecycle hooks."""
        task = asyncio.create_task(self.refresh(guild_id, snapshot))
        self._refresh_tasks.add(task)
        task.add_done_callback(self._refresh_tasks.discard)
        return task

    async def invalidate_if_channel_changed(self, guild_id: int, voice_channel_id: int) -> bool:
        lock = self._post_locks.setdefault(guild_id, asyncio.Lock())
        async with lock:
            record = self.registry.get(guild_id)
            if record is None or record.voice_channel_id == voice_channel_id:
                return False
            self.registry.pop_if(guild_id, record)
            self._cancel_bump(guild_id)
            await self._disable_record(record)
            return True

    async def drop_if_channel(self, guild_id: int, channel_id: int) -> bool:
        """Forget a panel bound to a deleted voice room or destination channel."""
        lock = self._post_locks.setdefault(guild_id, asyncio.Lock())
        async with lock:
            record = self.registry.get(guild_id)
            if record is None:
                return False
            destination_id = getattr(record.destination, "id", None)
            if (
                record.voice_channel_id != channel_id
                and destination_id != channel_id
            ):
                return False
            self.registry.pop_if(guild_id, record)
            self._cancel_bump(guild_id)
            await self._disable_record(record)
            return True

    def drop_message(self, message_id: int) -> bool:
        for record in self.registry.values():
            if record.message.id == message_id:
                dropped = self.registry.pop_if(record.guild_id, record)
                if dropped:
                    self._cancel_bump(record.guild_id)
                    record.view.stop()
                return dropped
        return False

    def _cancel_bump(self, guild_id: int) -> None:
        self._bump_versions[guild_id] = self._bump_versions.get(guild_id, 0) + 1
        wakeup = self._bump_wakeups.get(guild_id)
        if wakeup is not None:
            wakeup.set()

    async def close(self) -> None:
        self._closing = True
        records = self.registry.values()
        for record in records:
            self.registry.pop_if(record.guild_id, record)
        for wakeup in self._bump_wakeups.values():
            wakeup.set()
        refresh_tasks = tuple(self._refresh_tasks)
        bump_tasks = tuple(self._bump_tasks.values())
        self._bump_tasks.clear()
        for task in refresh_tasks:
            task.cancel()
        if refresh_tasks:
            await asyncio.gather(*refresh_tasks, return_exceptions=True)
        # Let an in-flight repost finish and clean up its just-sent message.
        # Cancelling the HTTP await could leave a live, unregistered panel if
        # Discord accepted the send immediately before cancellation.
        if bump_tasks:
            await asyncio.gather(*bump_tasks, return_exceptions=True)
        await asyncio.gather(
            *(self._disable_record(record) for record in records),
            return_exceptions=True,
        )
        self._bump_intervals.clear()
        self._bump_wakeups.clear()
        self._bump_versions.clear()
        self._post_locks.clear()

    @staticmethod
    async def _disable_record(record: MusicPanelRecord) -> None:
        async with record.lock:
            _disable(record.view)
            try:
                with contextlib.suppress(
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    await record.message.edit(view=record.view)
            finally:
                record.view.stop()

    @staticmethod
    async def _delete_record(record: MusicPanelRecord) -> None:
        """Delete a superseded automatic-bump message, disabling on failure."""
        async with record.lock:
            _disable(record.view)
            record.view.stop()
            try:
                await record.message.delete()
                return
            except discord.NotFound:
                return
            except (discord.Forbidden, discord.HTTPException):
                pass
            with contextlib.suppress(
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                await record.message.edit(view=record.view)


__all__ = [
    "AddInputResult",
    "AddMusicModal",
    "ClearQueueConfirmation",
    "JumpModal",
    "MusicPanelManager",
    "MusicPanelRecord",
    "MusicPanelRegistry",
    "MusicPanelView",
    "MusicUIActions",
    "QueuePaginatorView",
    "SearchResultButton",
    "SearchResultView",
    "build_music_embed",
    "format_panel_bump_interval",
    "parse_panel_bump_interval",
]
