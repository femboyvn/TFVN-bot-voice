"""Command behavior: stop vs leave with an active TTS session."""

from __future__ import annotations

import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import discord
from discord.ext import commands

from src.config import Settings
from src.media import MediaBatch, MediaExtractionError, QueuedTrack, SearchResult
from src.cogs.music import MusicCog
from src.voice import VoiceConnectionFailed
from src.music_ui import (
    PANEL_INTERACTION_TOKEN,
    ClearQueueConfirmation,
    QueueEditModal,
    QueuePaginatorView,
)
from src.player import GuildAudioSettings, JumpResult, PlayerManager
from src.playlists import PlaybackSession
from src.recording import RecordingService, SyncResult, _write_take_zip
from src.session import DEFAULT_SPEECH_QUEUE_MAX, SessionManager
from src.soundboard import SoundboardEntry
from src.tts import TextToSpeech
from tests.test_recording import MemoryEncoder


class ChatRejoinTests(unittest.IsolatedAsyncioTestCase):
    """Drive the real session, command, and connection paths without Discord."""

    async def asyncSetUp(self) -> None:
        self.channel = MagicMock(spec=discord.VoiceChannel, id=7)
        self.channel.name = "Phòng nhạc"
        self.channel.connect = AsyncMock(side_effect=self._connect)
        self.guild = Mock(id=1, voice_client=None)
        self.guild.get_channel.return_value = self.channel
        self.bot = Mock(loop=asyncio.get_running_loop(), user=Mock(id=55))
        self.bot.get_guild.return_value = self.guild
        self.author = Mock(id=10, bot=False, display_name="Lan")
        self.author.voice.channel = self.channel
        self.ctx = Mock(
            guild=self.guild, author=self.author, prefix="!tfd ", send=AsyncMock()
        )
        tts = TextToSpeech(lang="vi")
        self.sessions = SessionManager(self.bot, tts, volume=0.7)
        players = PlayerManager(
            self.bot, Mock(), volume=0.7, idle_timeout=60, tts=tts,
            keep_connected=self.sessions.keep_connected,
        )
        self.sessions.bind_players(players)
        self.cog = MusicCog(
            self.bot, Settings(discord_token="test", voice_connect_retries=1),
            Mock(), players, self.sessions, Mock(), Mock(clear_playback=AsyncMock()),
        )
        self.addAsyncCleanup(self.sessions.close_all)
        self.addAsyncCleanup(players.close_all)
        self.addAsyncCleanup(self.cog.music_ui.close)
        self.synthesis = self.enterContext(
            patch.object(TextToSpeech, "create_audio_source", return_value=(Mock(), None))
        )

    async def _connect(self, **kwargs: object) -> discord.VoiceClient:
        client = MagicMock(spec=kwargs["cls"], channel=self.channel)
        client.is_connected.return_value = True
        client.is_playing.return_value = client.is_paused.return_value = False
        client.play.side_effect = lambda source, *, after: after(None)
        client.disconnect.side_effect = lambda **kw: setattr(
            self.guild, "voice_client", None
        )
        self.guild.voice_client = client
        return client

    async def _chat(self, text: str, *, channel_id: int = 7) -> None:
        await self.cog.on_message(Mock(
            guild=self.guild, author=self.author, channel=Mock(id=channel_id),
            clean_content=text,
        ))

    async def _turn_off_and_leave(self) -> None:
        await self.cog.join.callback(self.cog, self.ctx)
        interaction = MagicMock(guild=self.guild, user=self.author, extras={})
        await self.cog.ui_toggle_chat_reading(interaction, 1, 7)
        await self._chat("Không đọc khi đang tắt")
        await self.cog.leave.callback(self.cog, self.ctx)
        self.assertFalse(self.sessions.is_active(1))
        self.assertIsNone(self.guild.voice_client)
        self.assertIsNone(self.cog.music_ui.get(1))

    async def test_join_without_panel_reads_after_off_leave_and_late_disconnect(self) -> None:
        await self._turn_off_and_leave()
        await self.cog.join.callback(self.cog, self.ctx)
        confirmation = self.ctx.send.await_args.args[0]
        self.assertIn("Đã bật đọc tin nhắn", confirmation)
        self.assertIn("<#7>", confirmation)
        await self.cog.on_voice_state_update(
            Mock(id=55, bot=True, guild=self.guild), Mock(channel=self.channel),
            Mock(channel=None),
        )
        self.assertTrue(self.cog.ui_chat_reading_enabled(1))
        await self._chat("Kênh khác", channel_id=8)
        await self._chat("!tfd join")
        await self._chat("Chào lần nữa")
        await asyncio.wait_for(self.sessions.get(1)._queue.join(), 1)
        self.synthesis.assert_called_once_with("Chào lần nữa", volume=0.7)
        self.guild.voice_client.play.assert_called_once()

    async def test_delayed_move_cannot_stop_a_new_session_in_the_same_room(self) -> None:
        await self._turn_off_and_leave()
        member = Mock(id=55, bot=True, guild=self.guild)
        other = Mock(id=8)
        move = None

        async def reconnect(**kwargs: object) -> discord.VoiceClient:
            nonlocal move
            member.voice.channel = other
            move = asyncio.create_task(self.cog.on_voice_state_update(
                member, Mock(channel=self.channel), Mock(channel=other)
            ))
            # The move handler waits on the join command's guild lock.
            await asyncio.sleep(0)
            member.voice.channel = self.channel
            return await self._connect(**kwargs)

        self.channel.connect.side_effect = reconnect
        await self.cog.join.callback(self.cog, self.ctx)
        await asyncio.wait_for(move, 1)
        self.assertTrue(self.sessions.is_active(1))
        await self._chat("Vẫn đang đọc")
        await asyncio.wait_for(self.sessions.get(1)._queue.join(), 1)
        self.guild.voice_client.play.assert_called_once()

        # A real subsequent move must still stop reading the former room.
        member.voice.channel = other
        self.guild.voice_client.channel = other
        await self.cog.on_voice_state_update(
            member, Mock(channel=self.channel), Mock(channel=other)
        )
        self.assertFalse(self.sessions.is_active(1))

    async def test_two_quick_moves_still_stop_the_original_room_reader(self) -> None:
        await self.cog.join.callback(self.cog, self.ctx)
        member = Mock(id=55, bot=True, guild=self.guild)
        member.voice.channel = self.guild.voice_client.channel = Mock(id=9)
        await self.cog.on_voice_state_update(
            member, Mock(channel=self.channel), Mock(channel=Mock(id=8))
        )
        self.assertFalse(self.sessions.is_active(1))

    async def test_join_reads_first_chat_while_reconnecting_only_in_requested_room(self) -> None:
        await self._turn_off_and_leave()

        async def reconnect(**kwargs: object) -> discord.VoiceClient:
            await self._chat("Câu đầu")
            await self._chat("Kênh khác", channel_id=8)
            await self._chat("!tfd join")
            return await self._connect(**kwargs)

        self.channel.connect.side_effect = reconnect
        await self.cog.join.callback(self.cog, self.ctx)
        await self._chat("Câu sau")
        await asyncio.wait_for(self.sessions.get(1)._queue.join(), 1)
        self.assertEqual(
            [call.args[0] for call in self.synthesis.call_args_list],
            ["Câu đầu", "Câu sau"],
        )

    async def test_rejoin_does_not_wait_for_or_replay_previous_connection_audio(self) -> None:
        await self.cog.join.callback(self.cog, self.ctx)
        old = self.sessions.get(1)
        playing = asyncio.Event()
        # The old connection vanishes before its playback callback arrives.
        self.guild.voice_client.play.side_effect = lambda *a, **kw: playing.set()
        await self._chat("Đang đọc")
        await asyncio.wait_for(playing.wait(), 1)
        await self._chat("Đợi ở phiên cũ")
        self.guild.voice_client = None
        await self.cog.join.callback(self.cog, self.ctx)
        self.assertFalse(old.active)
        self.assertTrue(old._task.done())
        self.assertTrue(old._queue.empty())
        await asyncio.wait_for(old._queue.join(), 1)
        await self._chat("Phiên mới")
        await asyncio.wait_for(self.sessions.get(1)._queue.join(), 1)
        self.assertEqual(
            [call.args[0] for call in self.synthesis.call_args_list],
            ["Đang đọc", "Phiên mới"],
        )
        self.guild.voice_client.play.assert_called_once()

    async def test_repeated_join_on_a_live_connection_keeps_one_reader(self) -> None:
        await self.cog.join.callback(self.cog, self.ctx)
        current = self.sessions.get(1)
        await self.cog.join.callback(self.cog, self.ctx)
        self.assertIs(self.sessions.get(1), current)
        self.channel.connect.assert_awaited_once()
        await self._chat("Chỉ một lần")
        await asyncio.wait_for(current._queue.join(), 1)
        self.guild.voice_client.play.assert_called_once()

    async def test_join_recovers_when_the_reader_has_stopped(self) -> None:
        await self.cog.join.callback(self.cog, self.ctx)
        old = self.sessions.get(1)
        old._task.cancel()
        await asyncio.gather(old._task, return_exceptions=True)
        self.assertFalse(self.cog.ui_chat_reading_enabled(1))
        self.assertFalse(old.enqueue_speech("Phiên cũ"))
        await self.cog.join.callback(self.cog, self.ctx)
        self.assertIsNot(self.sessions.get(1), old)
        await self._chat("Đã trở lại")
        await asyncio.wait_for(self.sessions.get(1)._queue.join(), 1)
        self.guild.voice_client.play.assert_called_once()

    async def test_client_error_on_one_line_does_not_silence_the_next(self) -> None:
        await self.cog.join.callback(self.cog, self.ctx)
        client = self.guild.voice_client
        session = self.sessions.get(1)
        with patch.object(client, "is_playing", side_effect=RuntimeError("voice busy")):
            with self.assertLogs("src.session", level="ERROR") as logs:
                await self._chat("Lỗi tạm thời")
                await asyncio.wait_for(session._queue.join(), 1)
        self.assertNotIn("Lỗi tạm thời", str(logs.output))
        await self._chat("Đọc tiếp")
        await asyncio.wait_for(session._queue.join(), 1)
        self.synthesis.assert_called_once_with("Đọc tiếp", volume=0.7)
        client.play.assert_called_once()

    async def test_rejoin_drops_failed_attempts_and_chat_before_the_command(self) -> None:
        async def fail(**kwargs: object) -> None:
            await self._chat("Chưa vào được")
            raise discord.ClientException("Connection lost")

        self.channel.connect.side_effect = fail
        await self.cog.join.callback(self.cog, self.ctx)
        self.assertFalse(self.sessions.is_active(1))
        await self._chat("Ngoài phiên")
        self.channel.connect.side_effect = self._connect
        await self.cog.join.callback(self.cog, self.ctx)
        await self._chat("Phiên mới")
        await asyncio.wait_for(self.sessions.get(1)._queue.join(), 1)
        self.synthesis.assert_called_once_with("Phiên mới", volume=0.7)

    async def test_join_buffers_at_most_one_speech_queue_of_new_chat(self) -> None:
        async def reconnect(**kwargs: object) -> discord.VoiceClient:
            for index in range(DEFAULT_SPEECH_QUEUE_MAX + 2):
                await self._chat(f"Tin {index}")
            return await self._connect(**kwargs)

        self.channel.connect.side_effect = reconnect
        await self.cog.join.callback(self.cog, self.ctx)
        await asyncio.wait_for(self.sessions.get(1)._queue.join(), 2)
        self.assertEqual(self.synthesis.call_count, DEFAULT_SPEECH_QUEUE_MAX)
        self.assertEqual(self.synthesis.call_args_list[0].args[0], "Tin 2")


class StopVsLeaveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.bot = Mock()
        self.settings = Mock()
        self.settings.command_prefix = "!tfd "
        self.settings.tts_enabled = True
        self.media = Mock()
        self.players = Mock()
        self.players.add_state_listener = Mock()
        self.players.remove = AsyncMock()
        self.players.audio_settings = Mock(
            return_value=GuildAudioSettings(0.7, 0.2, "vi")
        )
        self.sessions = Mock()
        self.sessions.get.return_value = None
        self.soundboard = Mock()
        self.soundboard.list = AsyncMock(return_value=())
        self.soundboard.add_sound = AsyncMock()
        self.soundboard.remove_sound = AsyncMock()
        self.soundboard.store.get = AsyncMock(return_value=None)
        self.soundboard.store.mp3_path = Mock(return_value=None)
        self.settings.soundboard_max_seconds = 12
        self.playlists = Mock()
        self.playlists.save_playback = AsyncMock()
        self.playlists.clear_playback = AsyncMock()
        self.playlists.list_playback = AsyncMock(return_value=())
        self.cog = MusicCog(
            self.bot,
            self.settings,
            self.media,
            self.players,
            self.sessions,
            self.soundboard,
            self.playlists,
        )
        self.ctx = AsyncMock()
        self.ctx.interaction = None
        self.ctx.guild.id = 1
        self.ctx.prefix = "!tfd "
        self.ctx.voice_client = MagicMock()
        self.ctx.voice_client.is_connected.return_value = True
        self.ctx.voice_client.disconnect = AsyncMock()
        voice_channel = Mock()
        voice_channel.id = 7
        self.ctx.voice_client.channel = voice_channel
        self.ctx.guild.voice_client = self.ctx.voice_client
        self.ctx.author.voice.channel = voice_channel
        typing_context = MagicMock()
        typing_context.__aenter__ = AsyncMock(return_value=None)
        typing_context.__aexit__ = AsyncMock(return_value=None)
        self.ctx.typing = Mock(return_value=typing_context)

    async def test_missing_argument_shows_localized_usage_with_the_actual_prefix(self) -> None:
        self.ctx.command = self.cog.play
        self.ctx.prefix = "?"
        error = commands.MissingRequiredArgument(self.cog.play.clean_params["query"])
        await self.cog.cog_command_error(self.ctx, error)
        message = self.ctx.send.await_args.args[0]
        self.assertIn("?play <URL hoặc từ khóa>", message)
        self.assertNotIn("query", message)

    async def test_forbidden_panel_post_explains_required_permissions(self) -> None:
        self.ctx.command = self.cog.music
        denied = discord.Forbidden(Mock(status=403, reason="Forbidden"), "Denied")
        await self.cog.cog_command_error(self.ctx, commands.CommandInvokeError(denied))
        message = self.ctx.send.await_args.args[0]
        self.assertIn("quyền", message)
        self.assertIn("gửi tin nhắn", message.lower())
        self.assertNotIn("log", message)

    async def test_stop_with_session_keeps_connection_and_session(self) -> None:
        self.sessions.is_active.return_value = True
        player = Mock()
        player.stop_music = AsyncMock(return_value=True)
        self.players.get.return_value = player
        self.players.remove = AsyncMock()
        self.sessions.stop = AsyncMock()

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(),
        ) as disconnect:
            await self.cog.stop.callback(self.cog, self.ctx)

        player.stop_music.assert_awaited_once_with()
        self.players.remove.assert_not_awaited()
        self.sessions.stop.assert_not_called()
        disconnect.assert_not_awaited()
        self.ctx.voice_client.disconnect.assert_not_called()
        sent = self.ctx.send.await_args.args[0]
        self.assertIn("Đã dừng nhạc", sent)
        self.assertNotIn("rời", sent.lower())

    async def test_stop_without_session_keeps_voice_connection(self) -> None:
        self.sessions.is_active.return_value = False
        player = Mock()
        player.stop_music = AsyncMock(return_value=True)
        self.players.get.return_value = player
        self.players.remove = AsyncMock()
        self.sessions.stop = AsyncMock()

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(),
        ) as disconnect:
            await self.cog.stop.callback(self.cog, self.ctx)

        player.stop_music.assert_awaited_once_with()
        self.players.remove.assert_not_awaited()
        self.sessions.stop.assert_not_awaited()
        disconnect.assert_not_awaited()
        self.ctx.voice_client.disconnect.assert_not_awaited()
        sent = self.ctx.send.await_args.args[0]
        self.assertIn("Đã dừng nhạc", sent)
        self.assertIn("Dùng `!tfd leave`", sent)
        self.assertNotIn("Đã dừng và rời", sent)

    async def test_stop_without_player_keeps_voice_and_session(self) -> None:
        self.sessions.is_active.return_value = True
        self.sessions.stop = AsyncMock()
        self.players.get.return_value = None
        self.players.remove = AsyncMock()

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(),
        ) as disconnect:
            await self.cog.stop.callback(self.cog, self.ctx)

        self.players.remove.assert_not_awaited()
        self.sessions.stop.assert_not_awaited()
        disconnect.assert_not_awaited()
        self.ctx.voice_client.disconnect.assert_not_awaited()
        self.assertIn("Không có gì đang phát", self.ctx.send.await_args.args[0])

    async def test_leave_ends_session_and_disconnects(self) -> None:
        self.players.remove = AsyncMock(return_value=True)
        self.sessions.stop = AsyncMock(return_value=True)
        self.cog.music_ui.refresh = AsyncMock()

        await self.cog.leave.callback(self.cog, self.ctx)

        self.players.remove.assert_awaited_once_with(1, disconnect=False)
        self.sessions.stop.assert_awaited_once_with(1)
        self.playlists.clear_playback.assert_awaited_once_with(1)
        self.ctx.voice_client.disconnect.assert_awaited()
        self.cog.music_ui.refresh.assert_awaited_once_with(1)
        sent = self.ctx.send.await_args.args[0]
        self.assertIn("theo dõi", sent.lower())

    async def test_join_starts_session_and_refreshes_panel(self) -> None:
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.id = 7
        channel.name = "Phòng nhạc"
        self.ctx.voice_client.channel = channel
        self.ctx.author.voice.channel = channel
        self.cog._connect_for_context = AsyncMock(
            return_value=self.ctx.voice_client
        )
        self.sessions.is_active.return_value = False
        session = Mock()
        session.voice_channel_name = "Phòng nhạc"
        self.sessions.start.return_value = session
        self.cog.music_ui.refresh = AsyncMock()

        await self.cog.join.callback(self.cog, self.ctx)

        self.sessions.start.assert_called_once_with(self.ctx.guild, channel)
        self.cog.music_ui.refresh.assert_awaited_once_with(1)
        self.assertIn("theo dõi chat", self.ctx.send.await_args.args[0])

    async def test_join_after_turning_off_chat_updates_open_settings_and_reads(self) -> None:
        self.bot.loop = asyncio.get_running_loop()
        self.bot.get_guild.return_value = self.ctx.guild
        self.players.get.return_value = None
        tts = Mock()
        tts.create_audio_source.return_value = (Mock(), None)
        sessions = SessionManager(self.bot, tts, volume=0.7)
        self.cog.sessions = sessions
        self.addAsyncCleanup(sessions.close_all)
        self.addAsyncCleanup(self.cog.music_ui.close)
        channel = MagicMock(spec=discord.VoiceChannel, id=7)
        channel.name = "Phòng nhạc"
        client = MagicMock(spec=discord.VoiceClient, channel=channel)
        client.is_connected.return_value = True
        client.is_playing.return_value = client.is_paused.return_value = False
        client.play.side_effect = lambda source, *, after: after(None)
        self.ctx.guild.voice_client = self.ctx.voice_client = client
        self.ctx.author.voice.channel = channel
        self.ctx.author.id = 10
        await self.cog.join.callback(self.cog, self.ctx)
        await self.cog.music_ui.post_panel(self.ctx.channel, 1, 7)
        panel = self.cog.music_ui.get(1).view

        opened = self._make_panel_interaction()
        opened.response.is_done.return_value = False
        opened.response.send_message = AsyncMock()
        private_message = Mock(edit=AsyncMock())
        opened.original_response = AsyncMock(return_value=private_message)
        await panel.audio_settings.callback(opened)
        menu = opened.response.send_message.await_args.kwargs["view"]
        toggle = self._make_panel_interaction()
        toggle.response.defer = AsyncMock()
        toggle.edit_original_response = AsyncMock()
        await menu.read_chat.callback(toggle)
        self.assertFalse(sessions.is_active(1))
        self.assertEqual(menu.read_chat.label, "Đọc tin nhắn: Tắt")
        private_message.edit.assert_not_awaited()

        await self.cog.join.callback(self.cog, self.ctx)
        self.assertTrue(sessions.is_active(1))
        self.assertEqual(panel.toggle_chat_reading.label, "Đọc tin nhắn: Bật")
        message = Mock(
            guild=self.ctx.guild, channel=channel, clean_content="Xin chào",
            author=Mock(bot=False, id=10, display_name="Lan"),
        )
        await self.cog.on_message(message)
        await asyncio.wait_for(sessions.get(1)._queue.join(), 1)
        tts.create_audio_source.assert_called_once_with("Xin chào", volume=0.7)
        client.play.assert_called_once()
        self.assertEqual(menu.read_chat.label, "Đọc tin nhắn: Bật")
        private_message.edit.assert_awaited_once()
        self.assertIs(private_message.edit.await_args.kwargs["view"], menu)
        self.assertIsNone(private_message.edit.await_args.kwargs["content"])

    async def test_disabled_tts_does_not_join_or_suggest_a_silent_session(self) -> None:
        self.settings.tts_enabled = False
        self.ctx.prefix = "!bot "
        self.ctx.guild.voice_client = None
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.id = 7
        self.ctx.author.voice.channel = channel
        self.sessions.start.return_value.voice_channel_name = "Phòng nhạc"
        with patch(
            "src.cogs.music.get_or_connect_voice_client", return_value=Mock(channel=channel),
        ) as connect:
            for command, args in (
                (self.cog.join, ()), (self.cog.name_announce, ("on",)),
            ):
                with self.subTest(command=command.name):
                    self.ctx.send.reset_mock()
                    await command.callback(self.cog, self.ctx, *args)
                    self.ctx.send.assert_awaited_once()
                    message = self.ctx.send.await_args.args[0]
                    self.assertIn("TTS", message)
                    self.assertIn("tắt", message)
                    self.assertIn("!bot music", message)
                    self.assertNotIn("!bot join", message)
        connect.assert_not_awaited()
        self.sessions.start.assert_not_called()
        self.players.set_audio_settings.assert_not_called()

    async def test_join_after_disconnect_ignores_stale_session_room(self) -> None:
        stale_session = Mock()
        stale_session.active = True
        stale_session.voice_channel_id = 7
        stale_session.voice_channel_name = "Cũ"
        self.sessions.get.return_value = stale_session
        self.sessions.stop = AsyncMock(return_value=True)
        self.sessions.is_active.return_value = True
        self.sessions.start.return_value = stale_session
        self.ctx.guild.voice_client = None
        new_channel = MagicMock(spec=discord.VoiceChannel)
        new_channel.id = 99
        new_channel.name = "Mới"
        connected = Mock()
        connected.channel = new_channel
        self.ctx.author.voice.channel = new_channel
        self.cog.music_ui.invalidate_if_channel_changed = AsyncMock()
        self.cog.music_ui.refresh = AsyncMock()

        with patch(
            "src.cogs.music.get_or_connect_voice_client",
            new=AsyncMock(return_value=connected),
        ) as connect:
            await self.cog.join.callback(self.cog, self.ctx)

        connect.assert_awaited_once_with(self.ctx, self.settings)
        self.sessions.stop.assert_awaited_once_with(self.ctx.guild.id)
        self.sessions.start.assert_called_once_with(self.ctx.guild, new_channel)

    async def test_music_after_disconnect_does_not_require_deleted_session_room(
        self,
    ) -> None:
        stale_session = Mock()
        stale_session.active = True
        stale_session.voice_channel_id = 7
        self.sessions.get.return_value = stale_session
        self.sessions.stop = AsyncMock()
        self.ctx.guild.voice_client = None
        new_channel = Mock()
        new_channel.id = 99
        self.ctx.author.voice.channel = new_channel
        connected = Mock()
        connected.channel = new_channel
        player = Mock()
        self.players.get_or_create = AsyncMock(return_value=player)
        self.cog.music_ui.post_panel = AsyncMock()
        self.cog.music_ui.invalidate_if_channel_changed = AsyncMock()

        with patch(
            "src.cogs.music.get_or_connect_voice_client",
            new=AsyncMock(return_value=connected),
        ):
            await self.cog.music.callback(self.cog, self.ctx)

        self.sessions.stop.assert_awaited_once_with(1)
        self.cog.music_ui.post_panel.assert_awaited_once_with(
            self.ctx.channel,
            1,
            99,
        )

    async def test_music_treats_deleted_voice_channel_client_as_disconnected(
        self,
    ) -> None:
        stale_channel = Mock()
        stale_channel.id = 7
        self.ctx.voice_client.channel = stale_channel
        self.ctx.voice_client.is_connected.return_value = True
        self.ctx.guild.get_channel = Mock(return_value=None)
        new_channel = Mock()
        new_channel.id = 99
        self.ctx.author.voice.channel = new_channel
        connected = Mock()
        connected.channel = new_channel
        player = Mock()
        self.players.get_or_create = AsyncMock(return_value=player)
        self.cog.music_ui.post_panel = AsyncMock()
        self.cog.music_ui.invalidate_if_channel_changed = AsyncMock()
        self.sessions.stop = AsyncMock()

        with patch(
            "src.cogs.music.get_or_connect_voice_client",
            new=AsyncMock(return_value=connected),
        ):
            await self.cog.music.callback(self.cog, self.ctx)

        self.cog.music_ui.post_panel.assert_awaited_once_with(
            self.ctx.channel,
            1,
            99,
        )

    async def test_leave_cleans_up_when_bound_voice_channel_was_deleted(self) -> None:
        session = Mock()
        session.active = True
        session.voice_channel_id = 7
        self.sessions.get.return_value = session
        self.sessions.stop = AsyncMock(return_value=True)
        self.players.remove = AsyncMock(return_value=True)
        self.cog.music_ui.refresh = AsyncMock()
        self.ctx.guild.get_channel = Mock(return_value=None)
        other = Mock()
        other.id = 99
        self.ctx.author.voice.channel = other
        self.ctx.author.guild_permissions.administrator = True
        self.ctx.voice_client.is_connected.return_value = False

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(return_value=False),
        ) as disconnect:
            await self.cog.leave.callback(self.cog, self.ctx)

        self.sessions.stop.assert_awaited_once_with(1)
        self.players.remove.assert_awaited_once_with(1, disconnect=False)
        disconnect.assert_awaited_once_with(
            self.ctx.guild,
            expected_client=self.ctx.voice_client,
            force=True,
        )
        self.assertIn("đã xóa", self.ctx.send.await_args.args[0].lower())

    async def test_leave_force_clears_deleted_channel_without_a_session(self) -> None:
        self.sessions.get.return_value = None
        self.sessions.stop = AsyncMock(return_value=False)
        self.players.remove = AsyncMock(return_value=True)
        self.cog.music_ui.refresh = AsyncMock()
        self.ctx.guild.get_channel = Mock(return_value=None)
        self.ctx.voice_client.is_connected.return_value = True
        other = Mock()
        other.id = 99
        self.ctx.author.voice.channel = other
        self.ctx.author.guild_permissions.administrator = True

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(return_value=True),
        ) as disconnect:
            await self.cog.leave.callback(self.cog, self.ctx)

        disconnect.assert_awaited_once_with(
            self.ctx.guild,
            expected_client=self.ctx.voice_client,
            force=True,
        )
        self.players.remove.assert_awaited_once_with(1, disconnect=False)
        self.assertIn("đã xóa", self.ctx.send.await_args.args[0].lower())

    async def test_force_leave_drops_client_stuck_in_deleted_channel(self) -> None:
        self.sessions.get.return_value = None
        self.sessions.stop = AsyncMock(return_value=False)
        self.players.remove = AsyncMock(return_value=False)
        self.cog.music_ui.refresh = AsyncMock()
        self.ctx.guild.get_channel = Mock(return_value=None)
        self.ctx.voice_client.is_connected.return_value = True
        self.ctx.author.voice.channel = None
        self.ctx.author.guild_permissions.administrator = True

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(return_value=True),
        ) as disconnect:
            await self.cog.force_leave.callback(self.cog, self.ctx)

        disconnect.assert_awaited_once_with(
            self.ctx.guild,
            expected_client=self.ctx.voice_client,
            force=True,
        )
        self.assertIn("đã xóa", self.ctx.send.await_args.args[0].lower())

    async def test_force_leave_confirms_a_stale_cached_channel_was_deleted(self) -> None:
        channel = self.ctx.voice_client.channel
        self.ctx.guild.get_channel = Mock(return_value=channel)
        response = Mock(status=404, reason="Not Found")
        self.ctx.guild.fetch_channel = AsyncMock(
            side_effect=discord.NotFound(response, "Unknown Channel")
        )
        self.sessions.get.return_value = None
        self.sessions.stop = AsyncMock(return_value=False)
        self.players.remove = AsyncMock(return_value=True)
        self.cog.music_ui.refresh = AsyncMock()
        self.ctx.author.voice.channel = None
        self.ctx.author.guild_permissions.administrator = True

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(return_value=True),
        ) as disconnect:
            await self.cog.force_leave.callback(self.cog, self.ctx)

        self.ctx.guild.fetch_channel.assert_awaited_once_with(7)
        disconnect.assert_awaited_once_with(
            self.ctx.guild,
            expected_client=self.ctx.voice_client,
            force=True,
        )

    async def test_force_leave_rejects_a_live_room(self) -> None:
        channel = self.ctx.voice_client.channel
        self.ctx.guild.get_channel = Mock(return_value=channel)
        self.ctx.guild.fetch_channel = AsyncMock(return_value=channel)
        self.ctx.author.guild_permissions.administrator = True
        self.players.remove = AsyncMock()
        self.sessions.stop = AsyncMock()

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(),
        ) as disconnect:
            await self.cog.force_leave.callback(self.cog, self.ctx)

        disconnect.assert_not_awaited()
        self.players.remove.assert_not_awaited()
        self.sessions.stop.assert_not_awaited()
        sent = self.ctx.send.await_args.args[0]
        self.assertIn("leave", sent)
        self.assertNotIn("đã xóa", sent.lower())

    async def test_force_leave_reports_when_nothing_is_connected(self) -> None:
        self.ctx.guild.voice_client = None
        self.sessions.get.return_value = None
        self.ctx.author.guild_permissions.administrator = True
        self.players.remove = AsyncMock()
        self.sessions.stop = AsyncMock()

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(),
        ) as disconnect:
            await self.cog.force_leave.callback(self.cog, self.ctx)

        disconnect.assert_not_awaited()
        self.players.remove.assert_not_awaited()
        self.assertIn("chưa kết nối", self.ctx.send.await_args.args[0].lower())

    async def test_force_leave_requires_administrator(self) -> None:
        self.ctx.author.guild_permissions.administrator = False
        self.ctx.guild.get_channel = Mock(return_value=None)
        self.players.remove = AsyncMock()
        self.sessions.stop = AsyncMock()

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(),
        ) as disconnect:
            await self.cog.force_leave.callback(self.cog, self.ctx)

        disconnect.assert_not_awaited()
        self.players.remove.assert_not_awaited()
        self.sessions.stop.assert_not_awaited()
        self.assertIn("quản trị viên", self.ctx.send.await_args.args[0].lower())

    async def test_leave_on_deleted_channel_requires_administrator(self) -> None:
        self.ctx.author.guild_permissions.administrator = False
        self.ctx.guild.get_channel = Mock(return_value=None)
        self.sessions.get.return_value = None
        self.players.remove = AsyncMock()
        self.sessions.stop = AsyncMock()

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(),
        ) as disconnect:
            await self.cog.leave.callback(self.cog, self.ctx)

        disconnect.assert_not_awaited()
        self.players.remove.assert_not_awaited()
        self.sessions.stop.assert_not_awaited()
        self.assertIn("quản trị viên", self.ctx.send.await_args.args[0].lower())

    async def test_bot_voice_disconnect_stops_session_and_refreshes_panel(
        self,
    ) -> None:
        self.bot.user = Mock(id=55)
        member = Mock()
        member.id = 55
        member.guild = self.ctx.guild
        before = Mock()
        before.channel = Mock(id=7)
        after = Mock()
        after.channel = None
        self.sessions.get.return_value = Mock(active=True, voice_channel_id=7)
        self.sessions.stop = AsyncMock(return_value=True)
        self.players.remove = AsyncMock(return_value=True)
        self.ctx.voice_client.is_connected.return_value = False
        self.cog.music_ui.refresh = AsyncMock()
        self.cog.music_ui.drop_if_channel = AsyncMock()
        self.ctx.guild.get_channel = Mock(return_value=Mock())

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(return_value=False),
        ):
            await self.cog.on_voice_state_update(member, before, after)

        self.players.remove.assert_awaited_once_with(1, disconnect=False)
        self.sessions.stop.assert_awaited_once_with(1)
        self.cog.music_ui.refresh.assert_awaited_once_with(1)
        self.cog.music_ui.drop_if_channel.assert_not_awaited()

    async def test_human_join_schedules_joined_phrase(self) -> None:
        self.bot.user = Mock(id=55)
        self.cog._schedule_join_announcement = Mock()
        member = Mock()
        member.id = 9
        member.bot = False
        member.display_name = "Lan"
        member.guild = self.ctx.guild
        before = Mock()
        before.channel = None
        after = Mock()
        after.channel = Mock(id=7)

        await self.cog.on_voice_state_update(member, before, after)

        self.cog._schedule_join_announcement.assert_called_once_with(
            1, 7, "Lan đã tham gia",
        )
        self.sessions.stop.assert_not_called()

    async def test_human_leave_does_not_announce_a_name(self) -> None:
        self.bot.user = Mock(id=55)
        self.cog._schedule_join_announcement = Mock()
        member = Mock()
        member.id = 9
        member.bot = False
        member.display_name = "Lan"
        member.guild = self.ctx.guild
        before = Mock()
        before.channel = Mock(id=7)
        after = Mock()
        after.channel = None

        await self.cog.on_voice_state_update(member, before, after)

        self.cog._schedule_join_announcement.assert_not_called()

    async def test_enabled_leave_mute_and_deafen_are_scheduled(self) -> None:
        self.bot.user = Mock(id=55)
        self.cog._schedule_join_announcement = Mock()
        self.players.audio_settings.return_value = GuildAudioSettings(
            0.7,
            0.2,
            "vi",
            announce_leave=True,
            announce_mute=True,
            announce_deafen=True,
        )
        member = Mock()
        member.id = 9
        member.bot = False
        member.display_name = "Lan"
        member.guild = self.ctx.guild

        leave_before = Mock()
        leave_before.channel = Mock(id=7)
        leave_after = Mock()
        leave_after.channel = None
        await self.cog.on_voice_state_update(member, leave_before, leave_after)
        self.cog._schedule_join_announcement.assert_called_with(1, 7, "Lan đã rời đi")

        move_before = Mock()
        move_before.channel = Mock(id=7)
        move_after = Mock()
        move_after.channel = Mock(id=9)
        await self.cog.on_voice_state_update(member, move_before, move_after)
        self.cog._schedule_join_announcement.assert_called_with(1, 7, "Lan đã rời đi")

        mute_before = Mock()
        mute_before.channel = Mock(id=7)
        mute_before.self_mute = False
        mute_before.mute = False
        mute_before.self_deaf = False
        mute_before.deaf = False
        mute_after = Mock()
        mute_after.channel = Mock(id=7)
        mute_after.self_mute = True
        mute_after.mute = False
        mute_after.self_deaf = True
        mute_after.deaf = False
        await self.cog.on_voice_state_update(member, mute_before, mute_after)
        self.cog._schedule_join_announcement.assert_called_with(
            1, 7, "Lan đã tắt âm",
        )

        unmute_before = Mock()
        unmute_before.channel = Mock(id=7)
        unmute_before.self_mute = True
        unmute_before.mute = False
        unmute_before.self_deaf = False
        unmute_before.deaf = False
        unmute_after = Mock()
        unmute_after.channel = Mock(id=7)
        unmute_after.self_mute = False
        unmute_after.mute = False
        unmute_after.self_deaf = False
        unmute_after.deaf = False
        await self.cog.on_voice_state_update(member, unmute_before, unmute_after)
        self.cog._schedule_join_announcement.assert_called_with(
            1, 7, "Lan đã bật mic",
        )

        undeafen_before = Mock()
        undeafen_before.channel = Mock(id=7)
        undeafen_before.self_mute = True
        undeafen_before.mute = False
        undeafen_before.self_deaf = True
        undeafen_before.deaf = False
        undeafen_after = Mock()
        undeafen_after.channel = Mock(id=7)
        undeafen_after.self_mute = False
        undeafen_after.mute = False
        undeafen_after.self_deaf = False
        undeafen_after.deaf = False
        await self.cog.on_voice_state_update(member, undeafen_before, undeafen_after)
        self.cog._schedule_join_announcement.assert_called_with(
            1, 7, "Lan đã bật âm",
        )

        server_mute_before = Mock()
        server_mute_before.channel = Mock(id=7)
        server_mute_before.self_mute = False
        server_mute_before.mute = False
        server_mute_before.self_deaf = False
        server_mute_before.deaf = False
        server_mute_after = Mock()
        server_mute_after.channel = Mock(id=7)
        server_mute_after.self_mute = False
        server_mute_after.mute = True
        server_mute_after.self_deaf = False
        server_mute_after.deaf = False
        await self.cog.on_voice_state_update(
            member, server_mute_before, server_mute_after,
        )
        self.cog._schedule_join_announcement.assert_called_with(
            1, 7, "Lan đã bị nhét giẻ vào mồm",
        )

        server_deafen_after = Mock()
        server_deafen_after.channel = Mock(id=7)
        server_deafen_after.self_mute = False
        server_deafen_after.mute = True
        server_deafen_after.self_deaf = False
        server_deafen_after.deaf = True
        await self.cog.on_voice_state_update(
            member, server_mute_before, server_deafen_after,
        )
        self.cog._schedule_join_announcement.assert_called_with(
            1, 7, "Lan đã bị đấm thủng lỗ tai",
        )

    async def test_disabled_join_notice_stays_silent(self) -> None:
        self.bot.user = Mock(id=55)
        self.cog._schedule_join_announcement = Mock()
        self.players.audio_settings.return_value = GuildAudioSettings(
            0.7, 0.2, "vi", announce_join=False,
        )
        member = Mock()
        member.id = 9
        member.bot = False
        member.display_name = "Lan"
        member.guild = self.ctx.guild
        before = Mock()
        before.channel = None
        after = Mock()
        after.channel = Mock(id=7)

        await self.cog.on_voice_state_update(member, before, after)

        self.cog._schedule_join_announcement.assert_not_called()

    async def test_announce_join_name_uses_the_session_queue_when_active(self) -> None:
        session = Mock()
        session.active = True
        session.voice_channel_id = 7
        session.enqueue_speech = Mock(return_value=True)
        self.sessions.get.return_value = session
        self.bot.get_guild.return_value = self.ctx.guild
        self.players.get.return_value = Mock()

        await self.cog._announce_join_name(1, 7, "Lan")

        session.enqueue_speech.assert_called_once_with("Lan")
        self.players.get.return_value.speak_over_music.assert_not_called()

    async def test_announce_join_name_ducks_music_without_a_session(self) -> None:
        self.sessions.get.return_value = None
        player = Mock()
        player.speak_over_music = AsyncMock(return_value=True)
        self.players.get.return_value = player
        self.bot.get_guild.return_value = self.ctx.guild

        await self.cog._announce_join_name(1, 7, "Lan")

        player.speak_over_music.assert_awaited_once_with("Lan")

    async def test_standalone_join_announcement_uses_the_recording_tap(self) -> None:
        player = Mock(speak_over_music=AsyncMock(return_value=False))
        self.players.get.return_value = player
        self.bot.get_guild.return_value = self.ctx.guild
        with patch("src.cogs.music.play_tts_on_voice_client") as speak:
            await self.cog._announce_join_name(1, 7, "Lan")
        self.assertIs(speak.await_args.kwargs["frame_tap"], player.frame_tap)

    async def test_deleted_bound_voice_channel_drops_panel_and_session(self) -> None:
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.id = 7
        channel.guild = self.ctx.guild
        self.sessions.get.return_value = Mock(active=True, voice_channel_id=7)
        self.sessions.stop = AsyncMock(return_value=True)
        self.players.remove = AsyncMock(return_value=True)
        self.cog.music_ui.drop_if_channel = AsyncMock(return_value=True)
        self.cog.music_ui.refresh = AsyncMock()
        self.ctx.guild.get_channel = Mock(return_value=None)
        self.ctx.voice_client.is_connected.return_value = False

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(return_value=False),
        ) as disconnect:
            await self.cog.on_guild_channel_delete(channel)

        self.sessions.stop.assert_awaited_once_with(1)
        disconnect.assert_awaited_once_with(
            self.ctx.guild,
            expected_client=self.ctx.voice_client,
            force=True,
        )
        self.cog.music_ui.drop_if_channel.assert_awaited_once_with(1, 7)
        self.cog.music_ui.refresh.assert_not_awaited()

    async def test_unrelated_voice_channel_delete_does_not_stop_session(self) -> None:
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.id = 99
        channel.guild = self.ctx.guild
        self.sessions.get.return_value = Mock(active=True, voice_channel_id=7)
        self.sessions.stop = AsyncMock()
        self.players.remove = AsyncMock()
        self.cog.music_ui.drop_if_channel = AsyncMock()
        self.ctx.voice_client.is_connected.return_value = False

        await self.cog.on_guild_channel_delete(channel)

        self.sessions.stop.assert_not_awaited()
        self.players.remove.assert_not_awaited()
        self.cog.music_ui.drop_if_channel.assert_not_awaited()

    def _make_panel_interaction(self) -> MagicMock:
        interaction = MagicMock()
        interaction.guild = self.ctx.guild
        interaction.user = self.ctx.author
        interaction.channel = self.ctx.channel
        interaction.extras = {}
        return interaction

    async def test_queue_edits_use_the_order_shown_when_the_form_opened(self) -> None:
        manager = PlayerManager(self.bot, self.media, volume=0.7, idle_timeout=60)
        self.addAsyncCleanup(manager.remove, 1, disconnect=False)
        player = await manager.get_or_create(self.ctx.guild)
        self.players.get.return_value = player
        self.ctx.author.id = 10
        resolving = asyncio.Event()

        async def wait_for_stream(track):
            resolving.set()
            await asyncio.Event().wait()

        self.media.resolve_queued = wait_for_stream
        tracks = tuple(QueuedTrack(name, f"https://youtu.be/{name}") for name in "ABCD")
        await player.enqueue_many(tracks, self.ctx.channel)
        await asyncio.wait_for(resolving.wait(), 1)
        await self.cog.music_ui.post_panel(self.ctx.channel, 1, 7)
        self.addAsyncCleanup(self.cog.music_ui.close)
        panel = self.cog.music_ui.get(1).view
        queue = QueuePaginatorView(10, player.snapshot().queued, panel_view=panel)
        remove = QueueEditModal(queue, "remove")
        move = QueueEditModal(queue, "move")
        clear = ClearQueueConfirmation(panel, 10)
        remove.position._value = move.position._value = "1"
        move.destination._value = "2"
        for action in (remove.on_submit, move.on_submit, clear.confirm.callback):
            with self.subTest(action=action):
                interaction = self._make_panel_interaction()
                interaction.response.defer = AsyncMock()
                interaction.followup.send = AsyncMock()
                interaction.edit_original_response = AsyncMock()
                async with self.cog._operation_lock(1):
                    pending = asyncio.create_task(action(interaction))
                    await asyncio.sleep(0)
                    if action == remove.on_submit:
                        player.remove_queued(1)
                await pending
                self.assertEqual(player.snapshot().queued, tracks[2:])
                self.assertIn("đã thay đổi", interaction.followup.send.await_args.args[0])
                self.assertEqual(queue.queued, tracks[2:])

        fresh = QueueEditModal(queue, "remove")
        fresh.position._value = "1"
        await fresh.on_submit(interaction)
        self.assertEqual(player.snapshot().queued, tracks[3:])
        self.assertEqual(queue.queued, tracks[3:])

    def test_panel_voice_connection_state_uses_cached_guild(self) -> None:
        self.bot.get_guild = Mock(return_value=self.ctx.guild)

        self.assertTrue(self.cog.ui_voice_connected(1))
        self.ctx.voice_client.is_connected.return_value = False
        self.assertFalse(self.cog.ui_voice_connected(1))
        self.bot.get_guild.return_value = None
        self.assertFalse(self.cog.ui_voice_connected(1))

    async def test_panel_stop_keeps_voice_and_chat_session_state(self) -> None:
        interaction = self._make_panel_interaction()

        for session_active in (False, True):
            with self.subTest(session_active=session_active):
                player = Mock()
                player.stop_music = AsyncMock(return_value=True)
                self.players.get.return_value = player
                self.players.remove = AsyncMock()
                self.sessions.is_active.return_value = session_active
                self.sessions.stop = AsyncMock()

                with patch(
                    "src.cogs.music.disconnect_guild_voice_client",
                    new=AsyncMock(),
                ) as disconnect:
                    result = await self.cog.ui_stop(interaction, 1, 7)

                player.stop_music.assert_awaited_once_with()
                self.players.remove.assert_not_awaited()
                self.sessions.stop.assert_not_awaited()
                disconnect.assert_not_awaited()
                self.ctx.voice_client.disconnect.assert_not_awaited()
                self.assertIn("Đã dừng nhạc", result)
                self.assertNotIn("rời", result.lower())

    async def test_panel_stop_without_player_does_not_disconnect(self) -> None:
        interaction = self._make_panel_interaction()
        self.players.get.return_value = None
        self.players.remove = AsyncMock()
        self.sessions.is_active.return_value = False
        self.sessions.stop = AsyncMock()

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(),
        ) as disconnect:
            result = await self.cog.ui_stop(interaction, 1, 7)

        self.players.remove.assert_not_awaited()
        self.sessions.stop.assert_not_awaited()
        disconnect.assert_not_awaited()
        self.ctx.voice_client.disconnect.assert_not_awaited()
        self.assertIn("Không có gì đang phát", result)

    async def test_panel_leave_ends_session_music_and_voice(self) -> None:
        interaction = self._make_panel_interaction()
        self.players.remove = AsyncMock(return_value=True)
        self.sessions.stop = AsyncMock(return_value=True)

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(return_value=True),
        ) as disconnect:
            result = await self.cog.ui_leave(interaction, 1, 7)

        self.players.remove.assert_awaited_once_with(1, disconnect=False)
        self.sessions.stop.assert_awaited_once_with(1)
        disconnect.assert_awaited_once_with(
            interaction.guild,
            expected_client=self.ctx.voice_client,
        )
        self.assertIn("rời kênh thoại", result.lower())

    async def test_panel_leave_rejects_outside_room_without_mutation(
        self,
    ) -> None:
        interaction = self._make_panel_interaction()
        outside_channel = Mock()
        outside_channel.id = 99
        interaction.user.voice.channel = outside_channel
        self.players.remove = AsyncMock()
        self.sessions.stop = AsyncMock()

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(),
        ) as disconnect:
            result = await self.cog.ui_leave(interaction, 1, 7)

        self.players.remove.assert_not_awaited()
        self.sessions.stop.assert_not_awaited()
        disconnect.assert_not_awaited()
        self.assertIn("đúng kênh thoại", result.lower())

    async def test_panel_leave_rejects_stale_panel_without_mutation(
        self,
    ) -> None:
        interaction = self._make_panel_interaction()
        original_view = object()
        interaction.extras = {PANEL_INTERACTION_TOKEN: original_view}
        replacement = Mock()
        replacement.view = object()
        self.cog.music_ui.get = Mock(return_value=replacement)
        self.players.remove = AsyncMock()
        self.sessions.stop = AsyncMock()

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(),
        ) as disconnect:
            result = await self.cog.ui_leave(interaction, 1, 7)

        self.players.remove.assert_not_awaited()
        self.sessions.stop.assert_not_awaited()
        disconnect.assert_not_awaited()
        self.assertIn("thay thế", result.lower())

    async def test_panel_leave_reports_when_nothing_is_connected(self) -> None:
        interaction = self._make_panel_interaction()
        interaction.guild.voice_client = None
        self.players.remove = AsyncMock(return_value=False)
        self.sessions.stop = AsyncMock(return_value=False)

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(),
        ) as disconnect:
            result = await self.cog.ui_leave(interaction, 1, 7)

        self.players.remove.assert_not_awaited()
        self.sessions.stop.assert_not_awaited()
        disconnect.assert_not_awaited()
        self.assertIn("chưa kết nối", result.lower())

    async def test_panel_audio_settings_update_shared_guild_state(self) -> None:
        interaction = self._make_panel_interaction()
        requested = GuildAudioSettings(0.55, 0.15, "en", False)
        applied = GuildAudioSettings(0.55, 0.15, "en", False)
        session = Mock()
        session.active = True
        session.set_name_announce = Mock(return_value=False)
        self.sessions.get.return_value = session
        self.players.set_audio_settings = Mock(return_value=applied)
        self.sessions.refresh_tts_language = Mock(return_value=True)

        result = await self.cog.ui_update_audio_settings(
            interaction,
            1,
            7,
            requested,
        )

        self.players.set_audio_settings.assert_called_once_with(1, requested)
        self.sessions.refresh_tts_language.assert_called_once_with(1)
        session.set_name_announce.assert_called_once_with(False)
        self.assertIn("55%", result)
        self.assertIn("15%", result)
        self.assertIn("en", result)
        self.assertIn("Tắt", result)

    async def test_volume_form_keeps_toggles_changed_while_it_was_open(self) -> None:
        self.players.audio_settings.return_value = GuildAudioSettings(
            0.7, 0.2, "vi", True, announce_join=False, announce_leave=True,
            announce_deafen=True, announce_mute=True,
        )
        self.players.set_audio_settings.side_effect = lambda guild_id, settings: settings
        await self.cog.ui_update_audio_settings(
            self._make_panel_interaction(), 1, 7, GuildAudioSettings(0.55, 0.15, "en"),
        )
        self.players.set_audio_settings.assert_called_once_with(
            1, GuildAudioSettings(
                0.55, 0.15, "en", True, announce_join=False, announce_leave=True,
                announce_deafen=True, announce_mute=True,
            ),
        )

    async def test_panel_audio_settings_store_bump_interval_and_report_it(
        self,
    ) -> None:
        interaction = self._make_panel_interaction()
        requested = GuildAudioSettings(0.55, 0.15, "en")
        self.players.set_audio_settings = Mock(return_value=requested)
        self.sessions.refresh_tts_language = Mock(return_value=True)
        self.cog.music_ui.set_bump_interval_minutes = Mock()

        result = await self.cog.ui_update_audio_settings(
            interaction,
            1,
            7,
            requested,
            15,
        )

        self.players.set_audio_settings.assert_called_once_with(1, requested)
        self.sessions.refresh_tts_language.assert_called_once_with(1)
        self.cog.music_ui.set_bump_interval_minutes.assert_called_once_with(
            1,
            15,
        )
        self.assertIn("tự đưa bảng lên", result.lower())
        self.assertIn("mỗi 15 phút", result.lower())

    async def test_panel_audio_settings_reject_invalid_bump_interval_atomically(
        self,
    ) -> None:
        interaction = self._make_panel_interaction()
        requested = GuildAudioSettings(0.55, 0.15, "en")
        self.players.set_audio_settings = Mock()
        self.sessions.refresh_tts_language = Mock()
        self.cog.music_ui.set_bump_interval_minutes = Mock()

        result = await self.cog.ui_update_audio_settings(
            interaction,
            1,
            7,
            requested,
            1441,
        )

        self.players.set_audio_settings.assert_not_called()
        self.sessions.refresh_tts_language.assert_not_called()
        self.cog.music_ui.set_bump_interval_minutes.assert_not_called()
        self.assertIn("0 hoặc số phút từ 1 đến 1440", result)

    async def test_panel_audio_settings_persist_without_player_or_session(
        self,
    ) -> None:
        interaction = self._make_panel_interaction()
        requested = GuildAudioSettings(0.8, 0.3, "ja")
        self.players.get.return_value = None
        self.sessions.get.return_value = None
        self.players.set_audio_settings = Mock(return_value=requested)
        self.sessions.refresh_tts_language = Mock(return_value=False)

        result = await self.cog.ui_update_audio_settings(
            interaction,
            1,
            7,
            requested,
        )

        self.players.set_audio_settings.assert_called_once_with(1, requested)
        self.sessions.refresh_tts_language.assert_called_once_with(1)
        self.assertIn("Đã cập nhật", result)

    async def test_panel_audio_settings_with_tts_disabled_changes_only_music(
        self,
    ) -> None:
        interaction = self._make_panel_interaction()
        self.settings.tts_enabled = False
        current = GuildAudioSettings(0.7, 0.2, "vi", False)
        requested = GuildAudioSettings(1.25, 0.8, "en", True)
        music_only = GuildAudioSettings(1.25, 0.2, "vi", False)
        self.players.audio_settings = Mock(return_value=current)
        self.players.set_audio_settings = Mock(return_value=music_only)
        self.sessions.refresh_tts_language = Mock(return_value=False)
        self.sessions.get.return_value = Mock()

        result = await self.cog.ui_update_audio_settings(
            interaction,
            1,
            7,
            requested,
        )

        self.players.audio_settings.assert_called_once_with(1)
        self.players.set_audio_settings.assert_called_once_with(1, music_only)
        self.sessions.refresh_tts_language.assert_not_called()
        self.sessions.get.assert_not_called()
        self.assertEqual(requested, GuildAudioSettings(1.25, 0.8, "en", True))
        self.assertIn("125%", result)
        self.assertNotIn("Tham gia: Bật", result)
        self.assertIn("chỉ âm lượng nhạc", result.lower())

    async def test_panel_audio_settings_reject_outside_room_without_mutation(
        self,
    ) -> None:
        interaction = self._make_panel_interaction()
        outside_channel = Mock()
        outside_channel.id = 99
        interaction.user.voice.channel = outside_channel
        self.players.set_audio_settings = Mock()
        self.sessions.refresh_tts_language = Mock()
        self.cog.music_ui.set_bump_interval_minutes = Mock()

        result = await self.cog.ui_update_audio_settings(
            interaction,
            1,
            7,
            GuildAudioSettings(0.5, 0.2, "vi"),
            15,
        )

        self.players.set_audio_settings.assert_not_called()
        self.sessions.refresh_tts_language.assert_not_called()
        self.cog.music_ui.set_bump_interval_minutes.assert_not_called()
        self.assertIn("đúng kênh thoại", result.lower())

    async def test_panel_audio_settings_reject_stale_panel_without_mutation(
        self,
    ) -> None:
        interaction = self._make_panel_interaction()
        original_view = object()
        interaction.extras = {PANEL_INTERACTION_TOKEN: original_view}
        replacement = Mock()
        replacement.view = object()
        self.cog.music_ui.get = Mock(return_value=replacement)
        self.players.set_audio_settings = Mock()
        self.sessions.refresh_tts_language = Mock()
        self.cog.music_ui.set_bump_interval_minutes = Mock()

        result = await self.cog.ui_update_audio_settings(
            interaction,
            1,
            7,
            GuildAudioSettings(0.5, 0.2, "vi"),
            15,
        )

        self.players.set_audio_settings.assert_not_called()
        self.sessions.refresh_tts_language.assert_not_called()
        self.cog.music_ui.set_bump_interval_minutes.assert_not_called()
        self.assertIn("thay thế", result.lower())

    async def test_title_reading_toggle_updates_guild_preference(self) -> None:
        interaction = self._make_panel_interaction()
        self.players.toggle_title_announcements = Mock(return_value=False)

        result = await self.cog.ui_toggle_title_reading(interaction, 1, 7)

        self.players.toggle_title_announcements.assert_called_once_with(1)
        self.assertIn("tắt đọc tên bài", result.lower())
        self.assertIn("vẫn được gửi", result.lower())

    async def test_global_tts_gate_blocks_reading_toggles_and_state(self) -> None:
        interaction = self._make_panel_interaction()
        self.settings.tts_enabled = False
        self.players.title_announcements_enabled = Mock(return_value=True)
        self.players.toggle_title_announcements = Mock()
        self.sessions.is_active.return_value = True
        self.sessions.get = Mock()

        self.assertFalse(self.cog.ui_tts_available())
        self.assertFalse(self.cog.ui_title_reading_enabled(1))
        self.assertFalse(self.cog.ui_chat_reading_enabled(1))
        title_result = await self.cog.ui_toggle_title_reading(
            interaction,
            1,
            7,
        )
        chat_result = await self.cog.ui_toggle_chat_reading(
            interaction,
            1,
            7,
        )

        self.players.toggle_title_announcements.assert_not_called()
        self.sessions.get.assert_not_called()
        self.assertIn("cấu hình bot", title_result.lower())
        self.assertIn("cấu hình bot", chat_result.lower())

    async def test_title_toggle_rechecks_outsider_after_waiting_for_lock(
        self,
    ) -> None:
        interaction = self._make_panel_interaction()
        self.players.toggle_title_announcements = Mock()
        lock = self.cog._operation_lock(1)
        await lock.acquire()
        task = asyncio.create_task(
            self.cog.ui_toggle_title_reading(interaction, 1, 7)
        )
        try:
            await asyncio.sleep(0)
            outside = Mock()
            outside.id = 99
            interaction.user.voice.channel = outside
        finally:
            lock.release()

        result = await asyncio.wait_for(task, timeout=1.0)
        self.players.toggle_title_announcements.assert_not_called()
        self.assertIn("đúng kênh thoại", result.lower())

    async def test_chat_toggle_rechecks_stale_panel_after_waiting_for_lock(
        self,
    ) -> None:
        interaction = self._make_panel_interaction()
        original_view = object()
        interaction.extras = {PANEL_INTERACTION_TOKEN: original_view}
        current_record = Mock()
        current_record.view = original_view
        self.cog.music_ui.get = Mock(return_value=current_record)
        self.sessions.get = Mock()
        lock = self.cog._operation_lock(1)
        await lock.acquire()
        task = asyncio.create_task(
            self.cog.ui_toggle_chat_reading(interaction, 1, 7)
        )
        try:
            await asyncio.sleep(0)
            replacement = Mock()
            replacement.view = object()
            self.cog.music_ui.get.return_value = replacement
        finally:
            lock.release()

        result = await asyncio.wait_for(task, timeout=1.0)
        self.sessions.get.assert_not_called()
        self.assertIn("thay thế", result.lower())

    async def test_click_on_old_off_button_does_not_undo_join(self) -> None:
        interaction = self._make_panel_interaction()
        interaction.data = {"custom_id": "chat"}
        interaction.message.components = [
            Mock(children=[
                Mock(custom_id="title", style=discord.ButtonStyle.success),
                Mock(custom_id="chat", style=discord.ButtonStyle.secondary),
            ]),
        ]
        self.sessions.get.return_value = Mock(active=True, voice_channel_id=7)
        self.sessions.stop = AsyncMock()
        self.players.get.return_value = None
        result = await self.cog.ui_toggle_chat_reading(interaction, 1, 7)
        self.sessions.stop.assert_not_awaited()
        self.assertIn("đang bật", result)

    async def test_chat_toggle_on_reconnects_bound_room_and_starts_session(
        self,
    ) -> None:
        interaction = self._make_panel_interaction()
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.id = 7
        channel.name = "Phòng nhạc"
        interaction.user.voice.channel = channel
        interaction.guild.voice_client = None
        voice_client = MagicMock()
        voice_client.channel = channel
        self.sessions.get.return_value = None
        self.sessions.start = Mock()
        self.players.get.return_value = None

        with patch(
            "src.cogs.music.connect_member_voice_client",
            new=AsyncMock(return_value=voice_client),
        ) as connect:
            result = await self.cog.ui_toggle_chat_reading(
                interaction,
                1,
                7,
            )

        connect.assert_awaited_once_with(
            interaction.guild,
            interaction.user,
            self.settings,
            expected_channel_id=7,
        )
        self.sessions.start.assert_called_once_with(interaction.guild, channel)
        self.assertIn("bật đọc tin nhắn", result.lower())

    async def test_chat_toggle_off_preserves_current_music_and_connection(
        self,
    ) -> None:
        interaction = self._make_panel_interaction()
        session = Mock()
        session.active = True
        session.voice_channel_id = 7
        self.sessions.get.return_value = session
        self.sessions.stop = AsyncMock(return_value=True)
        player = Mock()
        snapshot = Mock()
        snapshot.current = QueuedTrack(
            "Đang phát",
            "https://www.youtube.com/watch?v=playing",
        )
        snapshot.queued = ()
        player.snapshot.return_value = snapshot
        self.players.get.return_value = player
        self.players.remove = AsyncMock()

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(),
        ) as disconnect:
            result = await self.cog.ui_toggle_chat_reading(
                interaction,
                1,
                7,
            )

        self.sessions.stop.assert_awaited_once_with(1)
        player.reserve_activity.assert_called_once_with()
        player.release_activity.assert_called_once_with()
        self.players.remove.assert_not_awaited()
        disconnect.assert_not_awaited()
        self.ctx.voice_client.disconnect.assert_not_awaited()
        self.assertIn("bot vẫn ở kênh thoại", result.lower())

    async def test_chat_toggle_off_keeps_connection_when_no_music_exists(
        self,
    ) -> None:
        interaction = self._make_panel_interaction()
        session = Mock()
        session.active = True
        session.voice_channel_id = 7
        self.sessions.get.return_value = session
        self.sessions.stop = AsyncMock(return_value=True)
        self.players.get.return_value = None
        self.players.remove = AsyncMock(return_value=False)

        with patch(
            "src.cogs.music.disconnect_guild_voice_client",
            new=AsyncMock(return_value=True),
        ) as disconnect:
            await self.cog.ui_toggle_chat_reading(interaction, 1, 7)

        self.sessions.stop.assert_awaited_once_with(1)
        self.players.remove.assert_not_awaited()
        disconnect.assert_not_awaited()
        self.ctx.voice_client.disconnect.assert_not_awaited()

    async def test_nameannounce_requires_active_session(self) -> None:
        self.sessions.get.return_value = None
        self.players.set_audio_settings = Mock()
        await self.cog.name_announce.callback(self.cog, self.ctx, "on")
        sent = self.ctx.send.await_args.args[0]
        self.assertIn("join", sent)
        self.players.set_audio_settings.assert_not_called()

    async def test_nameannounce_toggles_session_flag(self) -> None:
        session = Mock()
        session.active = True
        session.voice_channel_id = 7
        session.set_name_announce = Mock(return_value=False)
        self.sessions.get.return_value = session
        current = GuildAudioSettings(0.7, 0.2, "vi", True)
        self.players.audio_settings = Mock(return_value=current)
        self.players.set_audio_settings = Mock(
            return_value=GuildAudioSettings(0.7, 0.2, "vi", False)
        )

        await self.cog.name_announce.callback(self.cog, self.ctx, "off")
        session.set_name_announce.assert_called_once_with(False)
        self.players.set_audio_settings.assert_called_once_with(
            1,
            GuildAudioSettings(0.7, 0.2, "vi", False),
        )
        sent = self.ctx.send.await_args.args[0]
        self.assertIn("tắt", sent.lower())

    async def test_voice_notice_toggle_preserves_other_audio_settings(self) -> None:
        interaction = self._make_panel_interaction()
        current = GuildAudioSettings(
            0.7,
            0.2,
            "vi",
            True,
            announce_join=True,
            announce_mute=True,
        )
        updated = GuildAudioSettings(
            0.7,
            0.2,
            "vi",
            True,
            announce_join=False,
            announce_mute=True,
        )
        session = Mock()
        session.active = True
        session.set_name_announce = Mock()
        self.sessions.get.return_value = session
        self.players.audio_settings = Mock(return_value=current)
        self.players.set_audio_settings = Mock(return_value=updated)

        result = await self.cog.ui_toggle_voice_notice(interaction, 1, 7, "join")

        self.players.set_audio_settings.assert_called_once_with(1, updated)
        session.set_name_announce.assert_not_called()
        self.assertEqual(result, "Đã tắt thông báo người tham gia.")

    async def test_jump_converts_timestamp_and_restarts_current_track(self) -> None:
        player = Mock()
        player.jump.return_value = JumpResult.SUCCESS
        self.players.get = Mock(return_value=player)

        await self.cog.jump.callback(self.cog, self.ctx, "01:02:03")

        self.players.get.assert_called_once_with(1)
        player.jump.assert_called_once_with(3723)
        sent = self.ctx.send.await_args.args[0]
        self.assertIn("1:02:03", sent)

    async def test_jump_rejects_invalid_timestamp(self) -> None:
        self.players.get = Mock()

        await self.cog.jump.callback(self.cog, self.ctx, "01:60:00")

        self.players.get.assert_not_called()
        sent = self.ctx.send.await_args.args[0]
        self.assertIn("HH:MM:SS", sent)

    async def test_jump_reports_timestamp_outside_current_track(self) -> None:
        player = Mock()
        self.players.get = Mock(return_value=player)

        for result in (JumpResult.OUT_OF_RANGE, JumpResult.UNKNOWN_DURATION):
            with self.subTest(result=result):
                self.ctx.send.reset_mock()
                player.jump.return_value = result

                await self.cog.jump.callback(self.cog, self.ctx, "01:02:03")

                sent = self.ctx.send.await_args.args[0]
                self.assertIn("không tồn tại", sent.lower())

    async def test_jump_requires_current_playback(self) -> None:
        self.players.get = Mock(return_value=None)

        await self.cog.jump.callback(self.cog, self.ctx, "00:00:00")

        sent = self.ctx.send.await_args.args[0]
        self.assertIn("Không có gì", sent)

    async def test_outside_room_cannot_control_playback(self) -> None:
        other_channel = Mock()
        other_channel.id = 99
        self.ctx.author.voice.channel = other_channel
        self.players.get = Mock()

        await self.cog.skip.callback(self.cog, self.ctx)

        self.players.get.assert_not_called()
        sent = self.ctx.send.await_args.args[0]
        self.assertIn("kênh thoại của bot", sent)

    async def test_music_posts_room_bound_panel_and_reserves_player(self) -> None:
        player = Mock()
        self.players.get_or_create = AsyncMock(return_value=player)
        self.cog._connect_for_context = AsyncMock(
            return_value=self.ctx.voice_client
        )
        self.cog.music_ui.post_panel = AsyncMock()

        await self.cog.music.callback(self.cog, self.ctx)

        self.players.get_or_create.assert_awaited_once_with(self.ctx.guild)
        player.reserve_activity.assert_called_once_with()
        player.release_activity.assert_called_once_with()
        self.cog.music_ui.post_panel.assert_awaited_once_with(
            self.ctx.channel,
            1,
            7,
        )
        self.playlists.save_playback.assert_awaited()
        self.ctx.send.assert_not_awaited()

    async def test_slash_panels_acknowledge_before_connect_and_link_public_message(
        self,
    ) -> None:
        self.ctx.interaction = MagicMock(spec=discord.Interaction)
        self.ctx.channel.id = 8
        self.players.get.return_value = None
        self.players.get_or_create = AsyncMock(return_value=Mock())
        panel = MagicMock(jump_url="https://discord.com/channels/1/8/123")
        self.ctx.channel.send.return_value = panel

        async def connect(ctx, settings):
            ctx.defer.assert_awaited_once_with(ephemeral=True)
            return ctx.voice_client

        with patch("src.cogs.music.get_or_connect_voice_client", new=connect):
            for command in (self.cog.music, self.cog.record):
                with self.subTest(command=command.name):
                    self.ctx.reset_mock()
                    await command.callback(self.cog, self.ctx)
                    self.ctx.channel.send.assert_awaited_once()
                    self.ctx.send.assert_awaited_once()
                    self.assertIn(panel.jump_url, self.ctx.send.await_args.args[0])
                    self.assertTrue(self.ctx.send.await_args.kwargs["ephemeral"])

    async def test_slash_soundboard_acknowledges_before_opening_shared_picker(
        self,
    ) -> None:
        self.ctx.interaction = MagicMock(spec=discord.Interaction)
        self.players.get_or_create = AsyncMock(return_value=Mock())
        self.cog.music_ui.post_panel = AsyncMock()

        async def connect(ctx, settings):
            ctx.defer.assert_awaited_once_with()
            return ctx.voice_client

        with patch("src.cogs.music.get_or_connect_voice_client", new=connect):
            await self.cog.soundboard.callback(self.cog, self.ctx)

        self.ctx.send.assert_awaited_once()
        self.assertEqual(self.ctx.send.await_args.kwargs["embed"].title, "Bảng âm thanh")

    async def test_slash_music_denial_does_not_send_success_link(self) -> None:
        self.ctx.interaction = MagicMock(spec=discord.Interaction)
        self.ctx.author.voice.channel = None
        await self.cog.music.callback(self.cog, self.ctx)
        self.ctx.defer.assert_awaited_once_with(ephemeral=True)
        self.ctx.send.assert_awaited_once()
        self.assertIn("kênh thoại", self.ctx.send.await_args.args[0])
        self.ctx.channel.send.assert_not_awaited()

    def test_music_soundboard_and_playlist_are_hybrid_commands(self) -> None:
        for command in (self.cog.music, self.cog.soundboard, self.cog.playlist):
            self.assertIsInstance(command, commands.HybridCommand)

    async def test_skip_records_vote_until_majority(self) -> None:
        player = Mock()
        player.vote_skip.return_value = ("voted", 1, 2)
        self.players.get.return_value = player
        self.ctx.author.id = 10
        room = Mock()
        room.members = [Mock(bot=False), Mock(bot=False), Mock(bot=False)]
        self.ctx.guild.get_channel = Mock(return_value=room)

        await self.cog.skip.callback(self.cog, self.ctx)

        player.vote_skip.assert_called_once_with(10, voter_count=3)
        self.assertIn("1/2", self.ctx.send.await_args.args[0])

    async def test_ui_skip_uses_vote_skip(self) -> None:
        player = Mock()
        player.vote_skip.return_value = ("skipped", 2, 2)
        self.players.get.return_value = player
        interaction = self._make_panel_interaction()
        interaction.user.id = 10
        room = Mock()
        room.members = [Mock(bot=False), Mock(bot=False)]
        self.ctx.guild.get_channel = Mock(return_value=room)

        result = await self.cog.ui_skip(interaction, 1, 7)

        player.vote_skip.assert_called_once_with(10, voter_count=2)
        self.assertEqual(result, "Đã bỏ qua.")

    async def test_restore_rejoins_when_humans_remain(self) -> None:
        session = PlaybackSession(
            guild_id=1, voice_channel_id=7, text_channel_id=8,
            loop_current=False, loop_queue=True,
            current=QueuedTrack("Now", "https://youtu.be/now", 10),
            queued=(QueuedTrack("Next", "https://youtu.be/next", 10),),
        )
        self.playlists.list_playback = AsyncMock(return_value=(session,))
        voice = Mock()
        voice.members = [Mock(bot=False)]
        text = Mock()
        text.send = AsyncMock()
        guild = Mock()
        guild.id = 1
        guild.get_channel.side_effect = lambda channel_id: {7: voice, 8: text}[channel_id]
        self.bot.get_guild.return_value = guild
        player = Mock()
        player.enqueue_many = AsyncMock()
        self.players.get_or_create = AsyncMock(return_value=player)
        self.cog.music_ui.post_panel = AsyncMock()

        with patch("src.cogs.music.connect_voice_channel", new=AsyncMock()) as connect:
            await self.cog._restore_playback_sessions()

        connect.assert_awaited_once()
        self.assertTrue(player.loop_queue)
        player.enqueue_many.assert_awaited_once()
        self.cog.music_ui.post_panel.assert_awaited_once_with(text, 1, 7)

    async def test_restore_declares_disconnect_when_rejoin_times_out(self) -> None:
        session = PlaybackSession(
            guild_id=1,
            voice_channel_id=7,
            text_channel_id=8,
        )
        self.playlists.list_playback = AsyncMock(return_value=(session,))
        voice = Mock()
        voice.members = [Mock(bot=False)]
        text = Mock()
        text.send = AsyncMock()
        guild = Mock()
        guild.id = 1
        guild.get_channel.side_effect = lambda channel_id: {7: voice, 8: text}[channel_id]
        self.bot.get_guild.return_value = guild
        player = Mock()
        self.players.get_or_create = AsyncMock(return_value=player)
        self.players.remove = AsyncMock()
        self.sessions.stop = AsyncMock()
        self.cog.music_ui.refresh = AsyncMock()
        message = (
            "Hết thời gian kết nối lại kênh thoại. Bot đã dừng và ngắt kết nối."
        )

        with patch(
            "src.cogs.music.connect_voice_channel",
            new=AsyncMock(side_effect=VoiceConnectionFailed(message)),
        ):
            await self.cog._restore_playback_sessions()

        text.send.assert_awaited_once_with(message)
        self.players.remove.assert_awaited_once_with(1, disconnect=False)
        self.sessions.stop.assert_awaited_once_with(1)
        player.enqueue_many.assert_not_called()
        self.cog.music_ui.refresh.assert_awaited_once_with(1)

    async def test_failed_rejoin_stops_playback_and_declares_disconnect(self) -> None:
        self.players.remove = AsyncMock()
        self.sessions.stop = AsyncMock()
        self.cog.music_ui.refresh = AsyncMock()
        message = (
            "Hết thời gian kết nối lại kênh thoại. Bot đã dừng và ngắt kết nối."
        )

        with patch(
            "src.cogs.music.get_or_connect_voice_client",
            new=AsyncMock(side_effect=VoiceConnectionFailed(message)),
        ):
            result = await self.cog._connect_for_context(self.ctx)

        self.assertIsNone(result)
        self.ctx.send.assert_awaited_once_with(message)
        self.players.remove.assert_awaited_once_with(1, disconnect=False)
        self.sessions.stop.assert_awaited_once_with(1)
        self.cog.music_ui.refresh.assert_awaited_once_with(1)

    async def test_restore_skips_empty_room_and_non_list_members(self) -> None:
        session = PlaybackSession(1, 7, 8)
        voice = Mock()
        voice.members = []
        text = Mock()
        text.send = AsyncMock()
        guild = Mock()
        guild.get_channel.side_effect = lambda channel_id: voice if channel_id == 7 else text
        self.bot.get_guild.return_value = guild
        self.players.get_or_create = AsyncMock()

        await self.cog._restore_one_session(session)
        self.players.get_or_create.assert_not_awaited()

        voice.members = MagicMock()
        await self.cog._restore_one_session(session)
        self.players.get_or_create.assert_not_awaited()

    async def test_music_outsider_cannot_touch_player_or_replace_panel(self) -> None:
        other_channel = Mock()
        other_channel.id = 99
        self.ctx.author.voice.channel = other_channel
        self.players.get_or_create = AsyncMock()
        self.cog._connect_for_context = AsyncMock()
        self.cog.music_ui.post_panel = AsyncMock()

        await self.cog.music.callback(self.cog, self.ctx)

        self.players.get_or_create.assert_not_awaited()
        self.cog._connect_for_context.assert_not_awaited()
        self.cog.music_ui.post_panel.assert_not_awaited()
        self.assertIn(
            "kênh thoại của bot",
            self.ctx.send.await_args.args[0],
        )

    async def test_soundboard_posts_panel_and_picker(self) -> None:
        player = Mock()
        self.players.get_or_create = AsyncMock(return_value=player)
        self.cog._connect_for_context = AsyncMock(
            return_value=self.ctx.voice_client
        )
        self.cog.music_ui.post_panel = AsyncMock()
        sent = MagicMock()
        self.ctx.send = AsyncMock(return_value=sent)

        await self.cog.soundboard.callback(self.cog, self.ctx)

        self.cog.music_ui.post_panel.assert_awaited_once_with(
            self.ctx.channel,
            1,
            7,
        )
        self.soundboard.list.assert_awaited_once_with(1)
        self.ctx.send.assert_awaited()
        kwargs = self.ctx.send.await_args.kwargs
        self.assertEqual(kwargs["embed"].title, "Bảng âm thanh")
        self.assertIsNotNone(kwargs["view"])

    async def test_soundboard_outsider_does_not_post_panel_or_picker(self) -> None:
        other_channel = Mock()
        other_channel.id = 99
        self.ctx.author.voice.channel = other_channel
        self.cog.music_ui.post_panel = AsyncMock()

        await self.cog.soundboard.callback(self.cog, self.ctx)

        self.cog.music_ui.post_panel.assert_not_awaited()
        self.soundboard.list.assert_not_awaited()
        self.assertIn(
            "kênh thoại của bot",
            self.ctx.send.await_args.args[0],
        )

    async def test_outside_room_is_denied_before_media_extraction(self) -> None:
        other_channel = Mock()
        other_channel.id = 99
        self.ctx.author.voice.channel = other_channel
        self.media.prepare = AsyncMock()
        self.players.get_or_create = AsyncMock()

        await self.cog.play.callback(self.cog, self.ctx, query="slow playlist")

        self.media.prepare.assert_not_awaited()
        self.players.get_or_create.assert_not_awaited()
        sent = self.ctx.send.await_args.args[0]
        self.assertIn("kênh thoại của bot", sent)

    async def test_add_waits_until_concurrent_stop_finishes(self) -> None:
        item = QueuedTrack(
            "Bài mới",
            "https://www.youtube.com/watch?v=new",
            60,
        )
        self.media.prepare = AsyncMock(return_value=MediaBatch(items=(item,)))
        player = Mock()
        player.enqueue_many = AsyncMock(return_value=1)
        self.players.get_or_create = AsyncMock(return_value=player)
        self.cog._connect_for_context = AsyncMock(
            return_value=self.ctx.voice_client
        )
        self.sessions.is_active.return_value = False
        stop_started = asyncio.Event()
        allow_stop = asyncio.Event()

        async def blocked_stop() -> bool:
            stop_started.set()
            await allow_stop.wait()
            return True

        player.stop_music = AsyncMock(side_effect=blocked_stop)
        self.players.get.return_value = player
        self.players.remove = AsyncMock()
        stopping = asyncio.create_task(self.cog.stop.callback(self.cog, self.ctx))
        adding = None
        try:
            await asyncio.wait_for(stop_started.wait(), timeout=1.0)
            adding = asyncio.create_task(
                self.cog.play.callback(self.cog, self.ctx, query="Bài mới")
            )
            await asyncio.sleep(0)
            self.media.prepare.assert_awaited_once_with("Bài mới")
            self.players.get_or_create.assert_not_awaited()
            allow_stop.set()
            await asyncio.wait_for(stopping, timeout=1.0)
            await asyncio.wait_for(adding, timeout=1.0)
        finally:
            allow_stop.set()
            if not stopping.done():
                await stopping
            if adding is not None and not adding.done():
                await adding

        player.stop_music.assert_awaited_once_with()
        self.players.remove.assert_not_awaited()
        self.players.get_or_create.assert_awaited_once_with(self.ctx.guild)
        player.enqueue_many.assert_awaited_once_with((item,), self.ctx.channel)

    async def test_direct_modal_rejects_panel_replaced_during_extraction(self) -> None:
        old_view = object()
        old_record = Mock()
        old_record.view = old_view
        new_record = Mock()
        new_record.view = object()
        self.cog.music_ui.get = Mock(return_value=old_record)
        extraction_started = asyncio.Event()
        finish_extraction = asyncio.Event()
        item = QueuedTrack(
            "Bài chậm",
            "https://www.youtube.com/watch?v=slow",
            60,
        )

        async def prepare(_query: str) -> MediaBatch:
            extraction_started.set()
            await finish_extraction.wait()
            return MediaBatch(items=(item,))

        self.media.prepare = AsyncMock(side_effect=prepare)
        self.players.get_or_create = AsyncMock()
        interaction = MagicMock()
        interaction.guild = self.ctx.guild
        interaction.user = self.ctx.author
        interaction.channel = self.ctx.channel
        interaction.extras = {PANEL_INTERACTION_TOKEN: old_view}

        adding = asyncio.create_task(
            self.cog.ui_add_input(
                interaction,
                1,
                7,
                "https://www.youtube.com/watch?v=slow",
            )
        )
        try:
            await asyncio.wait_for(extraction_started.wait(), timeout=1.0)
            self.cog.music_ui.get.return_value = new_record
            finish_extraction.set()
            result = await asyncio.wait_for(adding, timeout=1.0)
        finally:
            finish_extraction.set()
            if not adding.done():
                await adding

        self.assertIn("thay thế", result.message)
        self.players.get_or_create.assert_not_awaited()

    async def test_ui_add_input_plain_query_returns_ordered_numbered_results(
        self,
    ) -> None:
        expected = [
            SearchResult("Bài một", "https://www.youtube.com/watch?v=one", 60),
            SearchResult("Bài hai", "https://www.youtube.com/watch?v=two", 120),
            SearchResult("Bài ba", "https://www.youtube.com/watch?v=three", 180),
        ]
        self.media.search = AsyncMock(return_value=expected)
        self.media.prepare = AsyncMock()
        self.players.get_or_create = AsyncMock()
        self.cog._enqueue_interaction_batch = AsyncMock()
        interaction = self._make_panel_interaction()

        result = await self.cog.ui_add_input(
            interaction,
            1,
            7,
            "  bài thử  ",
        )

        self.media.search.assert_awaited_once_with("bài thử", limit=5)
        self.assertEqual(
            result.message,
            "Chọn nút số tương ứng để thêm vào hàng đợi:",
        )
        self.assertEqual(result.results, tuple(expected))
        self.media.prepare.assert_not_awaited()
        self.cog._enqueue_interaction_batch.assert_not_awaited()
        self.players.get_or_create.assert_not_awaited()

    async def test_ui_add_input_plain_query_handles_empty_results_without_enqueue(
        self,
    ) -> None:
        self.media.search = AsyncMock(return_value=[])
        self.media.prepare = AsyncMock()
        self.players.get_or_create = AsyncMock()
        self.cog._enqueue_interaction_batch = AsyncMock()
        interaction = self._make_panel_interaction()

        result = await self.cog.ui_add_input(interaction, 1, 7, "không có bài")

        self.media.search.assert_awaited_once_with("không có bài", limit=5)
        self.assertEqual(result.message, "Không tìm thấy kết quả.")
        self.assertEqual(result.results, ())
        self.media.prepare.assert_not_awaited()
        self.cog._enqueue_interaction_batch.assert_not_awaited()
        self.players.get_or_create.assert_not_awaited()

    async def test_ui_add_input_plain_query_handles_extraction_failure_without_enqueue(
        self,
    ) -> None:
        self.media.search = AsyncMock(
            side_effect=MediaExtractionError("Tìm kiếm YouTube thất bại")
        )
        self.media.prepare = AsyncMock()
        self.players.get_or_create = AsyncMock()
        self.cog._enqueue_interaction_batch = AsyncMock()
        interaction = self._make_panel_interaction()

        result = await self.cog.ui_add_input(interaction, 1, 7, "bài bị lỗi")

        self.media.search.assert_awaited_once_with("bài bị lỗi", limit=5)
        self.assertEqual(result.message, "Tìm kiếm YouTube thất bại")
        self.assertEqual(result.results, ())
        self.media.prepare.assert_not_awaited()
        self.cog._enqueue_interaction_batch.assert_not_awaited()
        self.players.get_or_create.assert_not_awaited()

    async def test_ui_add_input_spotify_uri_enqueues_instead_of_searching(
        self,
    ) -> None:
        item = QueuedTrack(
            "Artist - Song",
            "https://www.youtube.com/watch?v=matched",
            200,
        )
        batch = MediaBatch(items=(item,))
        self.media.search = AsyncMock()
        self.media.prepare = AsyncMock(return_value=batch)
        self.cog._enqueue_interaction_batch = AsyncMock(return_value=None)
        interaction = self._make_panel_interaction()

        result = await self.cog.ui_add_input(
            interaction,
            1,
            7,
            "  spotify:track:abc123  ",
        )

        self.media.prepare.assert_awaited_once_with("spotify:track:abc123")
        self.media.search.assert_not_awaited()
        self.cog._enqueue_interaction_batch.assert_awaited_once()
        self.assertIn("Artist - Song", result.message)
        self.assertEqual(result.results, ())

    async def test_enqueue_uses_batch_playlist_path(self) -> None:
        item = QueuedTrack(
            "Bài thử",
            "https://www.youtube.com/watch?v=test",
            60,
        )
        self.media.prepare = AsyncMock(return_value=MediaBatch(items=(item,)))
        player = Mock()
        player.enqueue_many = AsyncMock(return_value=1)
        self.players.get_or_create = AsyncMock(return_value=player)
        self.cog._connect_for_context = AsyncMock(
            return_value=self.ctx.voice_client
        )

        await self.cog.play.callback(self.cog, self.ctx, query="Bài thử")

        self.media.prepare.assert_awaited_once_with("Bài thử")
        player.reserve_activity.assert_called_once_with()
        player.release_activity.assert_called_once_with()
        player.enqueue_many.assert_awaited_once_with((item,), self.ctx.channel)
        self.assertIn("Bài thử", self.ctx.send.await_args.args[0])

    async def test_ui_play_soundboard_plays_overlay_and_touches_player(self) -> None:
        entry = SoundboardEntry(
            id="abcd1234",
            name="bruh",
            mp3="abcd1234.mp3",
            source_url="https://www.myinstants.com/en/instant/bruh/",
            duration_ms=1100,
            added_by=10,
            added_at="2026-09-08T12:00:00+00:00",
        )
        clip = Path("/tmp/abcd1234.mp3")
        self.soundboard.store.get = AsyncMock(return_value=entry)
        self.soundboard.ensure_playable = AsyncMock(return_value=clip)
        player = Mock()
        player.play_overlay = AsyncMock(return_value=True)
        self.players.get_or_create = AsyncMock(return_value=player)
        interaction = self._make_panel_interaction()

        with patch(
            "src.cogs.music.connect_member_voice_client",
            new=AsyncMock(return_value=self.ctx.voice_client),
        ):
            result = await self.cog.ui_play_soundboard(
                interaction, 1, 7, "abcd1234"
            )

        player.play_overlay.assert_awaited_once_with(clip, timeout=17.0)
        player.touch.assert_called()
        self.assertIn("Đã phát", result)
        self.assertIn("bruh", result)
        player.enqueue_many = AsyncMock()
        player.enqueue_many.assert_not_awaited()

    async def test_ui_play_soundboard_rejects_wrong_room(self) -> None:
        other_channel = Mock()
        other_channel.id = 99
        self.ctx.author.voice.channel = other_channel
        self.soundboard.store.get = AsyncMock()
        interaction = self._make_panel_interaction()

        result = await self.cog.ui_play_soundboard(interaction, 1, 7, "abcd1234")

        self.assertIn("kênh thoại", result)
        self.soundboard.store.get.assert_not_awaited()

    async def test_ui_add_soundboard_saves_clip(self) -> None:
        entry = SoundboardEntry(
            id="abcd1234",
            name="bruh",
            mp3="abcd1234.mp3",
            source_url="https://www.myinstants.com/en/instant/bruh/",
            duration_ms=1100,
            added_by=10,
            added_at="2026-09-08T12:00:00+00:00",
        )
        self.soundboard.add_sound = AsyncMock(return_value=entry)
        player = Mock()
        self.players.get_or_create = AsyncMock(return_value=player)
        interaction = self._make_panel_interaction()

        with patch(
            "src.cogs.music.connect_member_voice_client",
            new=AsyncMock(return_value=self.ctx.voice_client),
        ):
            result = await self.cog.ui_add_soundboard(
                interaction,
                1,
                7,
                "bruh",
                "https://www.myinstants.com/en/instant/bruh/",
            )

        self.soundboard.add_sound.assert_awaited_once()
        self.assertIn("Đã lưu", result)
        self.assertIn("bruh", result)

    async def test_ui_remove_soundboard_rejects_stale_panel(self) -> None:
        old_view = object()
        record = Mock()
        record.view = object()
        self.cog.music_ui.get = Mock(return_value=record)
        interaction = self._make_panel_interaction()
        interaction.extras = {PANEL_INTERACTION_TOKEN: old_view}

        result = await self.cog.ui_remove_soundboard(interaction, 1, 7, "abcd1234")

        self.assertIn("thay thế", result)
        self.soundboard.remove_sound.assert_not_awaited()


class RecordingCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bot = Mock()
        self.bot.loop = asyncio.get_running_loop()
        self.channel = Mock(spec=discord.TextChannel)
        self.channel.id = 8
        self.channel.send = AsyncMock()
        self.guild = Mock(id=1)
        self.voice = Mock(id=7)
        self.voice.name = "Phòng nhạc"
        self.client = self.guild.voice_client = Mock(channel=self.voice)
        self.client.is_connected.return_value = True
        self.client.is_playing.return_value = False
        self.client.is_paused.return_value = False
        self.client.disconnect = AsyncMock()
        self.bot.get_guild.return_value = self.guild
        self.bot.get_channel.return_value = self.channel
        self.interaction = Mock(guild=self.guild, channel=self.channel, extras={})
        self.interaction.user.id = 15
        self.interaction.user.voice.channel = self.voice
        self.players = PlayerManager(
            self.bot, Mock(), volume=0.7, idle_timeout=10, tts_enabled=False,
        )
        self.addAsyncCleanup(self.players.close_all)
        self.cog = MusicCog(
            self.bot, Mock(tts_enabled=False), Mock(), self.players, Mock(), Mock(), Mock(),
        )
        self.cog.recordings = RecordingService(
            Mock(recording_data_dir=tmp.name), encoder_factory=MemoryEncoder,
        )
        self.addAsyncCleanup(self.cog.close)

    async def test_repeat_record_links_existing_panel_without_redirecting_zip(self) -> None:
        ctx = MagicMock(
            guild=self.guild, author=self.interaction.user,
            channel=self.channel, interaction=None,
        )
        ctx.send = AsyncMock()
        ctx.defer = AsyncMock()
        panel = self.channel.send.return_value
        panel.jump_url = "https://discord.com/channels/1/8/123"
        await self.cog.record.callback(self.cog, ctx)
        ctx.send.assert_not_awaited()
        await self.cog.ui_start_recording(self.interaction, 1, 7)
        other = Mock(id=9, send=AsyncMock())
        ctx.channel = other
        await self.cog.record.callback(self.cog, ctx)
        await self.cog.ui_stop_recording(self.interaction, 1, 7)

        self.assertIn("file", self.channel.send.await_args.kwargs)
        other.send.assert_not_awaited()
        self.assertIn(panel.jump_url, ctx.send.await_args.args[0])

    async def test_replaced_recording_panel_does_not_receive_an_earlier_take(self) -> None:
        await self.cog.ui_start_recording(self.interaction, 1, 7)
        other = Mock(id=9, send=AsyncMock())
        await self.cog.recording_ui.post_panel(
            other, 1, 7, voice_channel_name=self.voice.name,
        )
        await self.cog.ui_stop_recording(self.interaction, 1, 7)
        self.assertEqual(other.send.await_count, 1)
        self.assertIn("file", self.channel.send.await_args.kwargs)

    async def test_recording_without_saved_channel_never_uses_a_new_panel(self) -> None:
        self.cog.recordings.start(
            guild_id=1, voice_channel_id=7, text_channel_id=None,
            starter_id=15, voice_channel_name=self.voice.name,
        )
        finished = await asyncio.to_thread(self.cog.recordings.stop, 1)
        await self.cog.recording_ui.post_panel(
            self.channel, 1, 7, voice_channel_name=self.voice.name,
        )
        delivered = await self.cog._send_take_result(
            self.guild, 1, finished, SyncResult(False, False, None),
        )
        self.assertFalse(delivered)
        self.channel.send.assert_awaited_once()

    async def test_missing_recording_channel_reports_where_the_zip_went(self) -> None:
        await self.cog.ui_start_recording(self.interaction, 1, 7)
        self.bot.get_channel.return_value = None
        self.bot.fetch_channel = AsyncMock(
            side_effect=discord.NotFound(Mock(status=404, reason="Not Found"), "Deleted"),
        )
        result = await self.cog.ui_stop_recording(self.interaction, 1, 7)
        self.assertIn("Đã lưu", result)
        self.assertIn("kênh ban đầu", result)
        self.channel.send.assert_not_awaited()

    async def test_disconnected_panel_does_not_prevent_saving(self) -> None:
        panel = await self.cog.recording_ui.post_panel(
            self.channel, 1, 7, voice_channel_name=self.voice.name,
        )
        panel.edit.side_effect = OSError("Connection reset")
        await self.cog.ui_start_recording(self.interaction, 1, 7)
        with self.assertLogs("src.recording_ui", level="WARNING"):
            result = await self.cog.ui_stop_recording(self.interaction, 1, 7)
        self.assertEqual(result, "")
        self.assertIn("file", self.channel.send.await_args.kwargs)

    async def test_missing_encoder_does_not_report_a_manifest_only_zip_as_saved(self) -> None:
        self.cog.recordings._factory = Mock(side_effect=OSError("Missing encoder"))
        await self.cog.ui_start_recording(self.interaction, 1, 7)
        with self.assertLogs("src", level="ERROR"):
            result = await self.cog.ui_stop_recording(self.interaction, 1, 7)
        self.assertIn("Không tạo được", result)
        self.channel.send.assert_not_awaited()

    async def test_partial_export_identifies_missing_audio_in_the_channel(self) -> None:
        def encoder(path: Path, bitrate: str) -> MemoryEncoder:
            if path.name.startswith("music."):
                raise OSError("Missing encoder")
            return MemoryEncoder(path, bitrate)

        self.cog.recordings._factory = encoder
        await self.cog.ui_start_recording(self.interaction, 1, 7)
        with self.assertLogs("src.recording", level="ERROR"):
            await self.cog.ui_stop_recording(self.interaction, 1, 7)
        message = self.channel.send.await_args.args[0]
        self.assertIn("Thiếu 1", message)
        self.assertNotIn("Track: nhạc", message)
        self.assertIn("file", self.channel.send.await_args.kwargs)

    async def test_voice_channel_deletion_finishes_recording_without_music_panel(self) -> None:
        self.cog.sessions.get.return_value = None
        self.cog.sessions.stop = AsyncMock()
        self.cog.playlists.clear_playback = AsyncMock()
        await self.cog.ui_start_recording(self.interaction, 1, 7)
        self.guild.voice_client = None
        self.guild.get_channel.return_value = None
        channel = Mock(spec=discord.VoiceChannel, id=7, guild=self.guild)
        await self.cog.on_guild_channel_delete(channel)
        self.assertIsNone(self.cog.recordings.active(1))
        self.assertIsNone(self.players.get(1))
        await self.cog.close()
        self.assertIn("file", self.channel.send.await_args.kwargs)

    async def test_recording_buttons_recheck_room_after_waiting_for_lock(self) -> None:
        for action in ("start", "stop"):
            with self.subTest(action=action):
                self.interaction.user.voice.channel = self.voice
                if action == "stop":
                    await self.cog.ui_start_recording(self.interaction, 1, 7)
                previous = self.cog.recordings.active(1)
                callback = getattr(self.cog, f"ui_{action}_recording")
                async with self.cog._operation_lock(1):
                    pending = asyncio.create_task(callback(self.interaction, 1, 7))
                    await asyncio.sleep(0)
                    self.interaction.user.voice.channel = None
                self.assertIn("kênh thoại", await pending)
                self.assertIs(self.cog.recordings.active(1), previous)

    async def test_deleting_panel_while_start_waits_cancels_the_request(self) -> None:
        self.channel.send.return_value.id = 234
        await self.cog.recording_ui.post_panel(
            self.channel, 1, 7, voice_channel_name=self.voice.name,
        )
        view = self.cog.recording_ui.get(1).view
        self.interaction.response.defer = AsyncMock()
        self.interaction.followup.send = AsyncMock()
        async with self.cog._operation_lock(1):
            task = asyncio.create_task(view.start_recording.callback(self.interaction))
            await asyncio.sleep(0)
            self.interaction.response.defer.assert_awaited_once()
            await self.cog.on_raw_message_delete(Mock(guild_id=1, message_id=234))
        await task
        self.assertIsNone(self.cog.recordings.active(1))
        self.client.listen.assert_not_called()
        self.assertIn("xóa", self.interaction.followup.send.await_args.args[0])

    async def test_record_before_music_captures_later_bot_audio(self) -> None:
        result = await self.cog.ui_start_recording(self.interaction, 1, 7)
        self.assertEqual(result, "")
        take = self.cog.recordings.active(1)
        player = await self.players.get_or_create(self.guild)
        self.assertIsNotNone(player.frame_tap)
        player.frame_tap.on_bot_frame(
            music=b"\x01\x00" * 1920, overlay=b"\x02\x00" * 1920,
            overlay_kind="soundboard",
        )

        self.assertEqual(await self.cog.ui_stop_recording(self.interaction, 1, 7), "")
        self.assertTrue(take.tracks["music"].received_audio)
        self.assertTrue(take.tracks["soundboard"].received_audio)
        self.assertIsNone(player.frame_tap)
        self.client.stop_listening.assert_called_once_with()

    async def test_recording_keeps_idle_player_until_take_stops(self) -> None:
        self.players.idle_timeout = 0.03
        player = await self.players.get_or_create(self.guild)
        self.assertEqual(await self.cog.ui_start_recording(self.interaction, 1, 7), "")
        await asyncio.sleep(0.12)
        self.assertIs(self.players.get(1), player)
        self.client.disconnect.assert_not_awaited()

        await self.cog.ui_stop_recording(self.interaction, 1, 7)
        await asyncio.wait_for(player._task, timeout=1.0)
        self.client.disconnect.assert_awaited_once()
        self.assertIsNone(self.players.get(1))

    async def test_recording_failure_releases_idle_player(self) -> None:
        self.players.idle_timeout = 0.03
        player = await self.players.get_or_create(self.guild)
        self.client.listen = None
        result = await self.cog.ui_start_recording(self.interaction, 1, 7)
        self.assertIn("Không nhận được", result)
        self.assertIsNone(self.cog.recordings.active(1))
        self.assertIsNone(player.frame_tap)
        await asyncio.wait_for(player._task, timeout=1.0)
        self.client.disconnect.assert_awaited_once()

    async def test_recording_storage_error_leaves_microphone_off_and_reports_failure(self) -> None:
        self.cog.recordings.root = self.cog.recordings.root / "blocked"
        self.cog.recordings.root.touch()
        with self.assertLogs("src.cogs.music", level="ERROR"):
            result = await self.cog.ui_start_recording(self.interaction, 1, 7)
        self.assertIn("Không thể bắt đầu ghi âm", result)
        self.assertIsNone(self.cog.recordings.active(1))
        self.client.listen.assert_not_called()

    async def test_slow_export_releases_controls_and_survives_a_cancelled_button(self) -> None:
        await self.cog.recording_ui.post_panel(
            self.channel, 1, 7, voice_channel_name=self.voice.name,
        )
        await self.cog.ui_start_recording(self.interaction, 1, 7)
        saving = asyncio.Event()
        release = threading.Event()

        def slow_zip(*args) -> None:
            self.bot.loop.call_soon_threadsafe(saving.set)
            if not release.wait(timeout=3):
                raise TimeoutError
            _write_take_zip(*args)

        with patch("src.recording._write_take_zip", side_effect=slow_zip):
            button = asyncio.create_task(self.cog.ui_stop_recording(self.interaction, 1, 7))
            try:
                await asyncio.wait_for(saving.wait(), timeout=1)
                self.client.stop_listening.assert_called_once_with()
                self.assertIsNone(self.players.get(1).frame_tap)
                self.assertFalse(self.cog._operation_lock(1).locked())
                panel = self.cog.recording_ui.get(1)
                self.assertTrue(panel.view.start_recording.disabled)
                self.assertTrue(panel.view.stop_recording.disabled)
                self.assertIn("Đang lưu", panel.message.edit.await_args.kwargs["embed"].description)
                self.assertIn("đang lưu", await self.cog.ui_start_recording(self.interaction, 1, 7))
                button.cancel()
            finally:
                release.set()
                await asyncio.gather(button, return_exceptions=True)
                await self.cog.close()
        self.assertIn("file", self.channel.send.await_args.kwargs)

    async def test_attachment_rejection_falls_back_to_the_saved_take_link(self) -> None:
        url = "https://example.test/saved-take.zip"
        self.cog.recordings.sync = Mock(return_value=SyncResult(True, False, url))
        self.channel.send.side_effect = [
            discord.HTTPException(Mock(status=413, reason="Too large"), "Too large"),
            Mock(),
        ]
        await self.cog.ui_start_recording(self.interaction, 1, 7)
        await self.cog.ui_stop_recording(self.interaction, 1, 7)

        self.assertEqual(self.channel.send.await_count, 2)
        upload, fallback = self.channel.send.await_args_list
        self.assertTrue(upload.kwargs["file"].fp.closed)
        self.assertNotIn("file", fallback.kwargs)
        self.assertIn(url, fallback.args[0])
        self.assertEqual(fallback.kwargs["allowed_mentions"].to_dict(), {"parse": []})

    async def test_stop_reports_when_finalizing_the_zip_fails(self) -> None:
        await self.cog.ui_start_recording(self.interaction, 1, 7)
        with (
            patch("src.recording._write_take_zip", side_effect=OSError("full")),
            self.assertLogs("src.cogs.music", level="ERROR"),
        ):
            result = await self.cog.ui_stop_recording(self.interaction, 1, 7)
        self.assertIn("Không", result)
        self.assertIn("bản ghi", result)
        self.assertIsNone(self.cog.recordings.active(1))
        self.assertIsNone(self.players.get(1).frame_tap)


if __name__ == "__main__":
    unittest.main()
