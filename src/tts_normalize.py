"""Vietnamese teencode standardization for TTS.

The normalizer is the TFVN-TTS-standardlization service
(https://github.com/femboyvn/TFVN-TTS-standardlization). Compose runs its
published image and this module calls ``POST /normalize``. The model keeps
about 190 BPE tokens, so longer lines are split before they are sent.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_NORMALIZER_TIMEOUT = 8.0
MIN_NORMALIZER_TIMEOUT = 0.5
MAX_NORMALIZER_TIMEOUT = 60.0
# Stay under the model's max_len of 192 tokens (BOS/EOS included).
NORMALIZE_CHUNK_CHARS = 160
MAX_RESPONSE_BYTES = 65_536

_SENTENCE_BREAK = re.compile(r"(?<=[.!?…])\s+")
_URL_ERROR = "TTS_NORMALIZER_URL must be an http or https base URL"

# (url, body, timeout) -> (status, body)
Transport = Callable[[str, bytes, float], tuple[int, bytes]]


class TTSNormalizeError(RuntimeError):
    """Raised when the teencode service cannot standardize a line."""


def normalize_tts_normalizer_url(value: str) -> str:
    """Return the service base URL, or ``""`` when unset.

    Accepts a bare origin or an origin whose path is ``/normalize``.
    Raises ``ValueError`` for anything else.
    """
    raw = (value or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    path = parsed.path.rstrip("/")
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or path not in {"", "/normalize"}
    ):
        raise ValueError(_URL_ERROR)
    return f"{parsed.scheme.lower()}://{parsed.netloc}"


def split_for_normalization(
    text: str,
    *,
    limit: int = NORMALIZE_CHUNK_CHARS,
) -> list[str]:
    """Split *text* into pieces the teencode model can read.

    Sentence boundaries are kept together while they fit in *limit*.
    A longer sentence is split on spaces. Rejoining the pieces with single
    spaces restores text that was already single-spaced.
    """
    cleaned = text.strip()
    if not cleaned:
        return []
    if limit <= 0 or len(cleaned) <= limit:
        return [cleaned]

    chunks: list[str] = []
    current = ""
    for sentence in _SENTENCE_BREAK.split(cleaned):
        if not sentence:
            continue
        if len(sentence) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_split_long(sentence, limit))
            continue
        if not current:
            current = sentence
            continue
        joined = f"{current} {sentence}"
        if len(joined) <= limit:
            current = joined
        else:
            chunks.append(current)
            current = sentence
    if current:
        chunks.append(current)
    return chunks


def _split_long(text: str, limit: int) -> list[str]:
    words = text.split()
    if not words:
        return [text[:limit]]
    chunks: list[str] = []
    current = ""
    for word in words:
        if len(word) > limit:
            if current:
                chunks.append(current)
                current = ""
            for start in range(0, len(word), limit):
                chunks.append(word[start : start + limit])
            continue
        candidate = word if not current else f"{current} {word}"
        if len(candidate) <= limit:
            current = candidate
        else:
            chunks.append(current)
            current = word
    if current:
        chunks.append(current)
    return chunks


def _urllib_post(url: str, body: bytes, timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "tfvn-bot-voice-tts",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.getcode() or 0
            payload = response.read(MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            payload = exc.read(MAX_RESPONSE_BYTES)
        finally:
            exc.close()
    except urllib.error.URLError as exc:
        raise TTSNormalizeError("teencode normalizer is unreachable") from exc
    return status, payload


class TeencodeNormalizer:
    """Client for ``POST /normalize`` on the standardization image."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = DEFAULT_NORMALIZER_TIMEOUT,
        transport: Transport | None = None,
    ) -> None:
        normalized = normalize_tts_normalizer_url(base_url)
        if not normalized:
            raise ValueError(_URL_ERROR)
        if not MIN_NORMALIZER_TIMEOUT <= timeout <= MAX_NORMALIZER_TIMEOUT:
            raise ValueError(
                "TTS_NORMALIZER_TIMEOUT must be between "
                f"{MIN_NORMALIZER_TIMEOUT} and {MAX_NORMALIZER_TIMEOUT}"
            )
        self.base_url = normalized
        self.timeout = timeout
        self._transport = transport or _urllib_post

    def __call__(self, text: str) -> str:
        """Standardize *text*. Speech calls the normalizer as a function."""
        return self.normalize(text)

    def normalize(self, text: str) -> str:
        """Return standardized Vietnamese for *text*.

        Raises :class:`TTSNormalizeError` when every chunk fails or *text*
        is empty after stripping. A failed chunk keeps its original wording
        when another chunk succeeded.
        """
        cleaned = text.strip()
        if not cleaned:
            raise TTSNormalizeError("TTS text must be non-empty")
        pieces = split_for_normalization(cleaned)
        outputs: list[str] = []
        failures = 0
        last_error: TTSNormalizeError | None = None
        for piece in pieces:
            try:
                outputs.append(self._normalize_piece(piece))
            except TTSNormalizeError as exc:
                failures += 1
                last_error = exc
                outputs.append(piece)
        if failures == len(pieces):
            raise TTSNormalizeError(
                f"teencode normalizer failed: {last_error}"
            ) from last_error
        if failures:
            log.warning(
                "TTS text standardization kept %s original chunk(s)",
                failures,
            )
        return " ".join(outputs)

    def _normalize_piece(self, text: str) -> str:
        body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
        status, payload = self._transport(
            f"{self.base_url}/normalize",
            body,
            self.timeout,
        )
        try:
            parsed: Any = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TTSNormalizeError(
                f"teencode normalizer returned invalid JSON (HTTP {status})"
            ) from exc
        if status != 200 or not isinstance(parsed, dict):
            raise TTSNormalizeError(f"teencode normalizer HTTP {status}")
        output = parsed.get("output")
        if not isinstance(output, str) or not output.strip():
            raise TTSNormalizeError("teencode normalizer returned no text")
        return output.strip()
