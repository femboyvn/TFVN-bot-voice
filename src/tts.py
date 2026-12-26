"""Text-to-speech synthesis for voice-channel announcements.

Keeps synthesis (text → audio file) separate from Discord connect/play so unit
tests can exercise the real transform without a voice client.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import tempfile
from collections.abc import Callable
from functools import lru_cache, partial
from pathlib import Path

import discord

from .tts_normalize import TTSNormalizeError
from .voice import stop_playback

log = logging.getLogger(__name__)

# Local temp files need no reconnect flags (unlike remote media streams).
TTS_FFMPEG_OPTIONS: dict[str, str] = {
    "options": "-vn",
}

# Base cap for short clips; longer text gets a scaled timeout (see helper below).
TTS_PLAYBACK_TIMEOUT = 90.0
TTS_PLAYBACK_TIMEOUT_MAX = 300.0
# gTTS defaults to waiting forever, which would stall every later chat line.
# Bound connection setup and waiting for response data per HTTP request.
GTTS_REQUEST_TIMEOUT = (5.0, 15.0)


def tts_playback_timeout(text: str) -> float:
    """Seconds to allow for speaking *text* (scales with length; Vietnamese is slower)."""
    # ~0.12s per character + headroom for synthesis/FFmpeg startup.
    scaled = 12.0 + len(text) * 0.14
    return max(TTS_PLAYBACK_TIMEOUT, min(TTS_PLAYBACK_TIMEOUT_MAX, scaled))

Synthesizer = Callable[[str, Path], None]
TextNormalizer = Callable[[str], str]


class TTSError(RuntimeError):
    """Raised when speech cannot be synthesized into playable audio."""


@lru_cache(maxsize=1)
def supported_tts_languages() -> dict[str, str]:
    """Return the locally available gTTS language-code mapping."""
    from gtts.lang import tts_langs

    return dict(tts_langs())


def normalize_tts_language(value: str) -> str:
    """Normalize a user-supplied language code to gTTS's canonical spelling."""
    candidate = value.strip().replace("_", "-")
    if not candidate:
        raise ValueError("TTS language must be non-empty")
    by_casefold = {
        code.casefold(): code for code in supported_tts_languages()
    }
    try:
        return by_casefold[candidate.casefold()]
    except KeyError as exc:
        raise ValueError(f"unsupported TTS language: {value}") from exc


def now_playing_speech(title: str) -> str:
    """Plain-speech phrase for now-playing announcements (Vietnamese UI)."""
    cleaned = (title or "").strip() or "Không có tiêu đề"
    return f"Đang phát {cleaned}"


def _gtts_synthesize(text: str, dest: Path, *, lang: str) -> None:
    """Write MP3 speech for *text* to *dest* using Google Translate TTS."""
    from gtts import gTTS

    gTTS(text=text, lang=lang, timeout=GTTS_REQUEST_TIMEOUT).save(str(dest))


class TextToSpeech:
    """Converts short announcement text into Discord-playable audio.

    The default backend is gTTS (network). Tests may inject a *synthesizer*
    that writes audio bytes locally so the real ``synthesize`` / source path
    is exercised without network I/O.
    """

    def __init__(
        self,
        *,
        lang: str = "en",
        synthesizer: Synthesizer | None = None,
        normalizer: TextNormalizer | None = None,
    ) -> None:
        self.lang = lang
        self._synthesizer = synthesizer
        self._normalizer = normalizer

    def with_language(self, lang: str) -> TextToSpeech:
        """Create an isolated service using *lang* and the same backend.

        Runtime guild settings use separate instances instead of mutating the
        bot-wide default. An in-flight synthesis can therefore finish with its
        captured language while later speech switches safely.
        """
        return TextToSpeech(
            lang=lang,
            synthesizer=self._synthesizer,
            normalizer=self._normalizer,
        )

    def synthesize(self, text: str) -> Path:
        """Turn non-empty *text* into a temporary audio file.

        Vietnamese lines are standardized before synthesis when a normalizer
        is configured. A failed or empty standardization speaks *text* as
        given. Returns a path the caller owns and must delete when finished.
        Raises :class:`TTSError` on empty input or failed generation.
        """
        cleaned = text.strip()
        if not cleaned:
            raise TTSError("TTS text must be non-empty")
        spoken = self._standardize(cleaned)

        fd, raw_path = tempfile.mkstemp(prefix="tfd-tts-", suffix=".mp3")
        os.close(fd)
        dest = Path(raw_path)
        try:
            synthesizer = self._synthesizer or self._default_synthesize
            synthesizer(spoken, dest)
            if not dest.is_file() or dest.stat().st_size == 0:
                raise TTSError("TTS produced empty audio")
        except TTSError:
            dest.unlink(missing_ok=True)
            raise
        except Exception as exc:
            dest.unlink(missing_ok=True)
            raise TTSError(f"TTS synthesis failed: {exc}") from exc
        return dest

    def create_audio_source(
        self,
        text: str,
        *,
        volume: float,
    ) -> tuple[discord.PCMVolumeTransformer, Path]:
        """Build a volume-transformed FFmpeg source for *text*.

        Returns ``(source, path)`` so the caller can clean up the temp file
        after playback finishes (or fails).
        """
        path = self.synthesize(text)
        try:
            source = discord.FFmpegPCMAudio(str(path), **TTS_FFMPEG_OPTIONS)
            return discord.PCMVolumeTransformer(source, volume=volume), path
        except Exception:
            path.unlink(missing_ok=True)
            raise

    def _standardize(self, text: str) -> str:
        """Return speech text, using the teencode service for Vietnamese."""
        normalizer = self._normalizer
        if normalizer is None or not self.lang.casefold().startswith("vi"):
            return text
        try:
            standardized = normalizer(text)
        except TTSNormalizeError as exc:
            log.warning(
                "TTS text standardization failed; speaking the original text: %s",
                exc,
            )
            return text
        except Exception:
            log.exception(
                "TTS text standardization failed; speaking the original text"
            )
            return text
        if not isinstance(standardized, str) or not standardized.strip():
            log.warning(
                "TTS text standardization returned no text; speaking the original"
            )
            return text
        return standardized.strip()

    def _default_synthesize(self, text: str, dest: Path) -> None:
        _gtts_synthesize(text, dest, lang=self.lang)


def _discard_speech(source: discord.AudioSource, path: Path) -> None:
    with contextlib.suppress(Exception):
        source.cleanup()
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def _discard_late_speech(
    work: asyncio.Future[tuple[discord.AudioSource, Path]],
) -> None:
    if work.cancelled() or work.exception() is not None:
        return
    source, path = work.result()
    try:
        work.get_loop().run_in_executor(None, _discard_speech, source, path)
    except RuntimeError:
        # The executor may already be shutting down with the bot.
        _discard_speech(source, path)


async def prepare_speech_source(
    tts: TextToSpeech, text: str, *, volume: float
) -> tuple[discord.AudioSource, Path]:
    """Keep ownership of a late FFmpeg source if its reader leaves mid-request."""
    work = asyncio.get_running_loop().run_in_executor(
        None, partial(tts.create_audio_source, text, volume=volume)
    )
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        # Cancelling the waiter cannot stop a running synthesis thread.
        work.add_done_callback(_discard_late_speech)
        raise


async def play_tts_on_voice_client(
    bot: discord.Client,
    voice_client: discord.VoiceClient,
    tts: TextToSpeech,
    text: str,
    *,
    volume: float,
    timeout: float | None = None,
    skip_if_busy: bool = True,
    frame_tap: object | None = None,
) -> bool:
    """Synthesize *text* and play it on *voice_client*.

    Returns True if playback was started and finished (or timed out after stop).
    Never raises into callers for synthesis/play failures — returns False instead.
    """
    if not voice_client.is_connected():
        return False

    if skip_if_busy and (voice_client.is_playing() or voice_client.is_paused()):
        log.warning("Voice client busy; skipping TTS")
        return False

    play_timeout = timeout if timeout is not None else tts_playback_timeout(text)

    audio_path: Path | None = None
    try:
        source, audio_path = await prepare_speech_source(tts, text, volume=volume)
    except TTSError as exc:
        log.warning("TTS synthesis skipped: %s", exc)
        return False
    except Exception:
        log.exception("Unexpected TTS failure")
        return False

    finished = asyncio.Event()

    def after(error: Exception | None) -> None:
        if error:
            log.error("TTS playback failed: %s", error)
        bot.loop.call_soon_threadsafe(finished.set)

    started = False
    try:
        # Re-check after synthesis (music may have started meanwhile).
        if not voice_client.is_connected():
            return False
        if skip_if_busy and (voice_client.is_playing() or voice_client.is_paused()):
            log.warning("Voice client became busy; skipping TTS")
            return False
        if frame_tap is not None and hasattr(frame_tap, "on_bot_frame"):
            from .recording import TappedAudioSource

            source = TappedAudioSource(source, frame_tap, "tts")
        voice_client.play(source, after=after)
        started = True
        try:
            await asyncio.wait_for(finished.wait(), timeout=play_timeout)
        except TimeoutError:
            log.warning("TTS playback timed out after %.1fs", play_timeout)
            if voice_client.is_playing():
                stop_playback(voice_client)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(finished.wait(), timeout=2.0)
        return True
    except Exception:
        log.exception("Could not play TTS")
        return False
    finally:
        if not started:
            # Discord only owns and cleans the source after play() succeeds.
            with contextlib.suppress(Exception):
                await asyncio.to_thread(source.cleanup)
        if audio_path is not None:
            with contextlib.suppress(OSError):
                audio_path.unlink(missing_ok=True)
