"""Optional message translation through a LibreTranslate-compatible server.

Off unless ``METOMAIL_TRANSLATE_URL`` is set. Translating a message sends its
text to that server, so the feature is opt-in and the UI says where the text
goes. LibreTranslate can be self-hosted, which keeps mail on your machines.

HTML is translated with the service's own ``format=html`` mode, so markup is
never spliced by hand. The result is rendered in the same script-less,
sandboxed frame as any other message.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlparse

MAX_CHARS = 50_000


class TranslateError(Exception):
    pass


@dataclass(frozen=True)
class Translator:
    url: str
    api_key: str = ""

    @classmethod
    def from_env(cls) -> Translator | None:
        url = os.environ.get("METOMAIL_TRANSLATE_URL", "").strip()
        if not url:
            return None
        if urlparse(url).scheme not in ("http", "https"):
            raise ValueError("METOMAIL_TRANSLATE_URL must be an http(s) URL")
        return cls(url.rstrip("/"), os.environ.get("METOMAIL_TRANSLATE_KEY", "").strip())

    @property
    def host(self) -> str:
        return urlparse(self.url).netloc

    def translate(
        self, text: str, target: str, html: bool, source: str = "auto"
    ) -> tuple[str, str]:
        if len(text) > MAX_CHARS:
            raise TranslateError("Message is too long to translate")
        body = {"q": text, "source": source, "target": target, "format": "html" if html else "text"}
        if self.api_key:
            body["api_key"] = self.api_key
        req = urllib.request.Request(
            f"{self.url}/translate",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read(5_000_000))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise TranslateError(f"Translation service unavailable: {exc}") from exc
        translated = data.get("translatedText")
        if not isinstance(translated, str):
            raise TranslateError(str(data.get("error") or "Unexpected translation response"))
        detected = data.get("detectedLanguage") or {}
        language = detected.get("language", source) if isinstance(detected, dict) else source
        return translated, str(language)
