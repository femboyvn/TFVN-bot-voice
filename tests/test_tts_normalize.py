"""Teencode standardization client tests. HTTP is injected at urllib."""

from __future__ import annotations

import io
import json
import unittest
import urllib.error
from unittest.mock import patch

from src.tts_normalize import (
    TTSNormalizeError,
    TeencodeNormalizer,
    normalize_tts_normalizer_url,
    split_for_normalization,
)


def _ok(output: str) -> tuple[int, bytes]:
    return 200, json.dumps({"output": output}).encode()


class SplitForNormalizationTests(unittest.TestCase):
    def test_keeps_a_short_line_intact(self) -> None:
        text = "c oi, e nho c qua"
        self.assertEqual(split_for_normalization(text), [text])

    def test_splits_sentences_that_do_not_fit_together(self) -> None:
        left = "a" * 100
        right = "b" * 100
        text = f"{left}. {right}."
        self.assertEqual(
            split_for_normalization(text, limit=160),
            [f"{left}.", f"{right}."],
        )

    def test_splits_a_long_sentence_on_spaces_and_rejoins(self) -> None:
        text = ("c oi " * 40).strip()
        parts = split_for_normalization(text, limit=160)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(part) <= 160 for part in parts))
        self.assertEqual(" ".join(parts), text)

    def test_blank_text_has_no_chunks(self) -> None:
        self.assertEqual(split_for_normalization("   "), [])


class NormalizerUrlTests(unittest.TestCase):
    def test_canonicalizes_the_service_origin(self) -> None:
        self.assertEqual(normalize_tts_normalizer_url("  "), "")
        self.assertEqual(
            normalize_tts_normalizer_url("https://example.com:8080/normalize"),
            "https://example.com:8080",
        )

    def test_rejects_credentials_and_other_paths(self) -> None:
        for value in (
            "ftp://example.com",
            "http://user:secret@example.com",
            "http://example.com/v1",
            "http://example.com?x=1",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    normalize_tts_normalizer_url(value)


class TeencodeNormalizerTests(unittest.TestCase):
    def test_posts_one_line_and_returns_output(self) -> None:
        calls: list[tuple[str, bytes, float]] = []

        def transport(
            url: str,
            body: bytes,
            timeout: float,
        ) -> tuple[int, bytes]:
            calls.append((url, body, timeout))
            self.assertEqual(
                json.loads(body.decode("utf-8")),
                {"text": "c oi, e nho c qua"},
            )
            return _ok("chị ơi, em nhớ chị quá")

        normalizer = TeencodeNormalizer(
            "http://tts-normalizer:8080/normalize",
            timeout=3,
            transport=transport,
        )
        self.assertEqual(normalizer.base_url, "http://tts-normalizer:8080")
        self.assertEqual(
            normalizer.normalize("  c oi, e nho c qua  "),
            "chị ơi, em nhớ chị quá",
        )
        self.assertEqual(calls[0][0], "http://tts-normalizer:8080/normalize")
        self.assertEqual(calls[0][2], 3)

    def test_keeps_a_failed_chunk_when_another_succeeds(self) -> None:
        good = "g" * 150
        bad = "b" * 150
        text = f"{good}. {bad}."

        def transport(
            _url: str,
            body: bytes,
            _timeout: float,
        ) -> tuple[int, bytes]:
            piece = json.loads(body.decode("utf-8"))["text"]
            if piece.startswith("b"):
                return 503, b"{}"
            return _ok("ok")

        normalizer = TeencodeNormalizer(
            "http://tts-normalizer:8080",
            transport=transport,
        )
        self.assertEqual(normalizer.normalize(text), f"ok {bad}.")

    def test_raises_when_every_chunk_fails(self) -> None:
        normalizer = TeencodeNormalizer(
            "http://tts-normalizer:8080",
            transport=lambda _url, _body, _timeout: (500, b'{"error":"boom"}'),
        )
        with self.assertRaisesRegex(TTSNormalizeError, "failed"):
            normalizer.normalize("c oi")

    def test_raises_on_empty_or_invalid_output(self) -> None:
        cases = (
            (200, b'{"output":"  "}'),
            (200, b'{"input":"c oi"}'),
            (200, b"not-json"),
            (200, b'"chi"'),
        )
        for status, payload in cases:
            with self.subTest(payload=payload):
                normalizer = TeencodeNormalizer(
                    "http://tts-normalizer:8080",
                    transport=lambda _url, _body, _timeout, status=status, payload=payload: (
                        status,
                        payload,
                    ),
                )
                with self.assertRaises(TTSNormalizeError):
                    normalizer.normalize("c oi")

    def test_rejects_bad_constructor_arguments(self) -> None:
        with self.assertRaises(ValueError):
            TeencodeNormalizer("   ")
        with self.assertRaises(ValueError):
            TeencodeNormalizer("http://tts-normalizer:8080", timeout=0.1)


class UrllibTransportTests(unittest.TestCase):
    def test_default_transport_posts_json(self) -> None:
        captured: dict[str, object] = {}

        class _Response:
            def read(self, _limit: int = -1) -> bytes:
                return '{"output":"chị ơi"}'.encode()

            def getcode(self) -> int:
                return 200

            def __enter__(self) -> _Response:
                return self

            def __exit__(self, *_args: object) -> bool:
                return False

        def urlopen(request: urllib.request.Request, timeout: float) -> _Response:
            captured["url"] = request.full_url
            captured["method"] = request.method
            captured["data"] = request.data
            captured["timeout"] = timeout
            captured["content_type"] = request.get_header("Content-type")
            return _Response()

        with patch("src.tts_normalize.urllib.request.urlopen", urlopen):
            normalizer = TeencodeNormalizer(
                "http://127.0.0.1:8080",
                timeout=2.5,
            )
            self.assertEqual(normalizer.normalize("không"), "chị ơi")

        self.assertEqual(captured["url"], "http://127.0.0.1:8080/normalize")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["timeout"], 2.5)
        self.assertEqual(
            captured["content_type"],
            "application/json; charset=utf-8",
        )
        self.assertIsInstance(captured["data"], bytes)
        assert isinstance(captured["data"], bytes)
        self.assertEqual(
            json.loads(captured["data"].decode("utf-8")),
            {"text": "không"},
        )

    def test_http_error_and_unreachable_host_raise(self) -> None:
        def http_error(
            request: urllib.request.Request,
            timeout: float,
        ) -> object:
            raise urllib.error.HTTPError(
                request.full_url,
                500,
                "err",
                hdrs=None,
                fp=io.BytesIO(b'{"error":"fail"}'),
            )

        with patch("src.tts_normalize.urllib.request.urlopen", http_error):
            normalizer = TeencodeNormalizer("http://127.0.0.1:8080")
            with self.assertRaises(TTSNormalizeError):
                normalizer.normalize("c oi")

        def unreachable(
            _request: urllib.request.Request,
            timeout: float,
        ) -> object:
            raise urllib.error.URLError("down")

        with patch("src.tts_normalize.urllib.request.urlopen", unreachable):
            normalizer = TeencodeNormalizer("http://127.0.0.1:8080")
            with self.assertRaisesRegex(TTSNormalizeError, "unreachable"):
                normalizer.normalize("c oi")


if __name__ == "__main__":
    unittest.main()
