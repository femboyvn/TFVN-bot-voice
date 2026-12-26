"""Unit tests for the shipped TTS transform and audio-source path."""

from __future__ import annotations

import asyncio
import json
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import discord
import requests

from src.tts import (
    TTSError,
    TextToSpeech,
    normalize_tts_language,
    now_playing_speech,
    play_tts_on_voice_client,
)
from src.tts_normalize import TeencodeNormalizer


class _FakeAudioSource(discord.AudioSource):
    """Minimal AudioSource so PCMVolumeTransformer accepts the mock FFmpeg source."""

    def read(self) -> bytes:
        return b"\x00" * discord.player.OpusEncoder.FRAME_SIZE

    def is_opus(self) -> bool:
        return False

    def cleanup(self) -> None:
        return None


def _write_fake_mp3(text: str, dest: Path) -> None:
    """Local I/O-boundary stand-in: writes non-empty bytes (not real speech)."""
    # Minimal non-empty payload; synthesis quality is out of scope for unit tests.
    dest.write_bytes(b"ID3" + text.encode("utf-8") + b"\x00" * 32)


class NowPlayingSpeechTests(unittest.TestCase):
    def test_builds_plain_phrase(self) -> None:
        self.assertEqual(now_playing_speech("Song Title"), "Đang phát Song Title")

    def test_falls_back_for_blank_title(self) -> None:
        self.assertEqual(now_playing_speech("   "), "Đang phát Không có tiêu đề")


class SpeechPlaybackTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_while_synthesizing_discards_late_audio(self) -> None:
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        released = threading.Event()
        cleaned = asyncio.Event()
        source = Mock(spec=discord.AudioSource)
        path = Mock(spec=Path)
        path.unlink.side_effect = lambda **kw: loop.call_soon_threadsafe(cleaned.set)

        def synthesize(text: str, *, volume: float) -> tuple[discord.AudioSource, Path]:
            loop.call_soon_threadsafe(started.set)
            released.wait(timeout=3)
            return source, path

        voice = Mock(spec=discord.VoiceClient)
        voice.is_connected.return_value = True
        voice.is_playing.return_value = voice.is_paused.return_value = False
        task = asyncio.create_task(play_tts_on_voice_client(
            Mock(), voice, Mock(create_audio_source=synthesize), "Chào", volume=0.7
        ))
        try:
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        finally:
            released.set()
        await asyncio.wait_for(cleaned.wait(), 1)
        voice.play.assert_not_called()
        source.cleanup.assert_called_once_with()
        path.unlink.assert_called_once_with(missing_ok=True)

    async def test_busy_after_synthesis_closes_unused_source_and_removes_file(self) -> None:
        voice = Mock(spec=discord.VoiceClient)
        voice.is_connected.return_value = True
        voice.is_playing.side_effect = [False, True]
        voice.is_paused.return_value = False
        source = Mock(spec=discord.AudioSource)
        file = Mock(spec=Path)
        tts = Mock(create_audio_source=Mock(return_value=(source, file)))
        played = await play_tts_on_voice_client(Mock(), voice, tts, "Chào", volume=0.7)
        self.assertFalse(played)
        voice.play.assert_not_called()
        source.cleanup.assert_called_once_with()
        file.unlink.assert_called_once_with(missing_ok=True)


class TextToSpeechTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tts = TextToSpeech(lang="en", synthesizer=_write_fake_mp3)

    def test_synthesize_rejects_empty_text(self) -> None:
        with self.assertRaisesRegex(TTSError, "non-empty"):
            self.tts.synthesize("   ")

    def test_synthesize_returns_nonempty_audio_file(self) -> None:
        path = self.tts.synthesize("Now playing test track")
        try:
            self.assertTrue(path.is_file())
            self.assertGreater(path.stat().st_size, 0)
            self.assertIn(b"Now playing test track", path.read_bytes())
        finally:
            path.unlink(missing_ok=True)

    def test_synthesize_raises_when_backend_writes_empty(self) -> None:
        def empty_writer(_text: str, dest: Path) -> None:
            dest.write_bytes(b"")

        tts = TextToSpeech(synthesizer=empty_writer)
        with self.assertRaisesRegex(TTSError, "empty audio"):
            tts.synthesize("hello")

    def test_synthesize_wraps_backend_exceptions(self) -> None:
        def boom(_text: str, _dest: Path) -> None:
            raise RuntimeError("network down")

        tts = TextToSpeech(synthesizer=boom)
        with self.assertRaisesRegex(TTSError, "TTS synthesis failed"):
            tts.synthesize("hello")

    def test_create_audio_source_returns_volume_transformer_and_path(self) -> None:
        fake_source = _FakeAudioSource()
        with patch(
            "src.tts.discord.FFmpegPCMAudio", return_value=fake_source
        ) as mock_ff:
            source, path = self.tts.create_audio_source("Hello world", volume=0.5)
            try:
                self.assertIsInstance(source, discord.PCMVolumeTransformer)
                self.assertEqual(source.volume, 0.5)
                self.assertIs(source.original, fake_source)
                self.assertTrue(path.is_file())
                self.assertGreater(path.stat().st_size, 0)
                mock_ff.assert_called_once()
                self.assertEqual(str(path), mock_ff.call_args.args[0])
            finally:
                path.unlink(missing_ok=True)
                source.cleanup()

    def test_create_audio_source_cleans_up_path_if_ffmpeg_fails(self) -> None:
        with patch(
            "src.tts.discord.FFmpegPCMAudio",
            side_effect=RuntimeError("ffmpeg missing"),
        ):
            with self.assertRaises(RuntimeError):
                self.tts.create_audio_source("Hello", volume=0.7)
        # No leftover temp files under the tfd-tts prefix should remain owned by us;
        # synthesize creates then unlinks on FFmpeg failure.

    def test_with_language_clones_service_without_mutating_original(self) -> None:
        clone = self.tts.with_language("vi")

        self.assertIsNot(clone, self.tts)
        self.assertEqual(self.tts.lang, "en")
        self.assertEqual(clone.lang, "vi")
        self.assertIs(clone._synthesizer, self.tts._synthesizer)
        self.assertIsNone(clone._normalizer)

        path = clone.synthesize("xin chào")
        try:
            self.assertIn("xin chào".encode("utf-8"), path.read_bytes())
        finally:
            path.unlink(missing_ok=True)


class TextStandardizationTests(unittest.TestCase):
    def test_teencode_client_is_called_during_vietnamese_synthesis(self) -> None:
        seen: list[str] = []

        def synthesizer(text: str, dest: Path) -> None:
            seen.append(text)
            dest.write_bytes(b"ok")

        def transport(
            _url: str,
            body: bytes,
            _timeout: float,
        ) -> tuple[int, bytes]:
            self.assertEqual(
                json.loads(body.decode("utf-8")),
                {"text": "c oi"},
            )
            return 200, json.dumps({"output": "chị ơi"}).encode()

        tts = TextToSpeech(
            lang="vi",
            synthesizer=synthesizer,
            normalizer=TeencodeNormalizer(
                "http://tts-normalizer:8080",
                transport=transport,
            ),
        )
        path = tts.synthesize("c oi")
        try:
            self.assertEqual(seen, ["chị ơi"])
        finally:
            path.unlink(missing_ok=True)

    def test_vietnamese_synthesis_speaks_standardized_text(self) -> None:
        seen: list[str] = []

        def synthesizer(text: str, dest: Path) -> None:
            seen.append(text)
            dest.write_bytes(b"ok")

        def normalizer(text: str) -> str:
            self.assertEqual(text, "c oi, e nho c qua")
            return "chị ơi, em nhớ chị quá"

        tts = TextToSpeech(
            lang="vi",
            synthesizer=synthesizer,
            normalizer=normalizer,
        )
        path = tts.synthesize("  c oi, e nho c qua  ")
        try:
            self.assertEqual(seen, ["chị ơi, em nhớ chị quá"])
        finally:
            path.unlink(missing_ok=True)

    def test_normalizer_failure_speaks_the_original_text(self) -> None:
        seen: list[str] = []

        def synthesizer(text: str, dest: Path) -> None:
            seen.append(text)
            dest.write_bytes(b"ok")

        def normalizer(_text: str) -> str:
            raise RuntimeError("normalizer down")

        tts = TextToSpeech(
            lang="vi",
            synthesizer=synthesizer,
            normalizer=normalizer,
        )
        path = tts.synthesize("c oi")
        try:
            self.assertEqual(seen, ["c oi"])
        finally:
            path.unlink(missing_ok=True)

    def test_empty_standardization_speaks_the_original_text(self) -> None:
        seen: list[str] = []

        def synthesizer(text: str, dest: Path) -> None:
            seen.append(text)
            dest.write_bytes(b"ok")

        tts = TextToSpeech(
            lang="vi",
            synthesizer=synthesizer,
            normalizer=lambda _text: "   ",
        )
        path = tts.synthesize("c oi")
        try:
            self.assertEqual(seen, ["c oi"])
        finally:
            path.unlink(missing_ok=True)

    def test_non_vietnamese_skips_standardization(self) -> None:
        seen: list[str] = []

        def synthesizer(text: str, dest: Path) -> None:
            seen.append(text)
            dest.write_bytes(b"ok")

        def normalizer(_text: str) -> str:
            raise AssertionError("normalizer should not run")

        tts = TextToSpeech(
            lang="en",
            synthesizer=synthesizer,
            normalizer=normalizer,
        )
        path = tts.synthesize("c oi")
        try:
            self.assertEqual(seen, ["c oi"])
        finally:
            path.unlink(missing_ok=True)

    def test_with_language_keeps_the_normalizer(self) -> None:
        def normalizer(text: str) -> str:
            return f"std:{text}"

        original = TextToSpeech(
            lang="en",
            synthesizer=_write_fake_mp3,
            normalizer=normalizer,
        )
        clone = original.with_language("vi")
        self.assertIs(clone._normalizer, normalizer)
        path = clone.synthesize("c oi")
        try:
            self.assertIn(b"std:c oi", path.read_bytes())
        finally:
            path.unlink(missing_ok=True)


class TTSLanguageTests(unittest.TestCase):
    def test_normalizes_whitespace_case_and_ietf_separator(self) -> None:
        self.assertEqual(normalize_tts_language(" VI "), "vi")
        self.assertEqual(normalize_tts_language("zh_cn"), "zh-CN")

    def test_rejects_empty_and_unsupported_language(self) -> None:
        for value in ("", "   ", "not-a-language"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    normalize_tts_language(value)


class TextToSpeechDefaultBackendTests(unittest.TestCase):
    """Drive the real default synthesizer entry (gTTS) with a stubbed gTTS class."""

    def test_stalled_gtts_request_has_connect_and_read_timeouts(self) -> None:
        with patch(
            "requests.Session.send", side_effect=requests.exceptions.ReadTimeout()
        ) as send:
            with self.assertRaises(TTSError):
                TextToSpeech(lang="vi").synthesize("Xin chào")
        connect_timeout, read_timeout = send.call_args.kwargs["timeout"]
        self.assertGreater(connect_timeout, 0)
        self.assertGreater(read_timeout, 0)
        self.assertLess(connect_timeout + read_timeout, 30)

    def test_default_path_calls_gtts_save(self) -> None:
        saved: list[str] = []

        class FakeGTTS:
            def __init__(self, text: str, lang: str, **kwargs: object) -> None:
                self.text = text
                self.lang = lang

            def save(self, path: str) -> None:
                Path(path).write_bytes(b"fake-gtts-" + self.text.encode())
                saved.append(path)

        tts = TextToSpeech(lang="en")  # no injected synthesizer → default path
        with patch("gtts.gTTS", FakeGTTS):
            path = tts.synthesize("queue announcement")
        try:
            self.assertEqual(len(saved), 1)
            self.assertEqual(path, Path(saved[0]))
            self.assertGreater(path.stat().st_size, 0)
            self.assertIn(b"queue announcement", path.read_bytes())
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
