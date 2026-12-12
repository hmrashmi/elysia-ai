from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from .registry import ToolError

_SENSITIVE_ADULT_CONTENT = re.compile(
    r"(?<!\w)18\s*\+(?!\w)|"
    r"\b(?:adult|nsfw|porn(?:ography|ographic)?|pornhub|xxx|onlyfans|erotic|nude|naked|hentai|"
    r"xvideos|xnxx|xhamster|redtube|youporn|spankbang|rule34)\b|"
    r"\bsex(?:ual)?\s+(?:content|video|videos|site|sites|images|pictures|chat)\b",
    re.IGNORECASE,
)

ALLOWED_BROWSER_DOMAINS = (
    "chatgpt.com",
    "openai.com",
    "whatsapp.com",
    "spotify.com",
    "youtube.com",
    "youtu.be",
)


def reject_sensitive_adult_content(*values: str) -> None:
    text = " ".join(unquote(value) for value in values if value)
    if _SENSITIVE_ADULT_CONTENT.search(text):
        raise ToolError("That content is sensitive, so I can't open it.")


def validate_browser_url(raw: str, *, allow_blank: bool = False) -> str:
    if allow_blank and raw == "about:blank":
        return raw
    reject_sensitive_adult_content(raw)
    try:
        parsed = urlsplit(raw)
    except ValueError as e:
        raise ToolError(f"Invalid browser URL: {e}") from e

    host = parsed.hostname
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        raise ToolError("Browser automation only allows HTTPS URLs without embedded credentials.")

    host = host.lower().rstrip(".")
    if not any(host == domain or host.endswith(f".{domain}") for domain in ALLOWED_BROWSER_DOMAINS):
        raise ToolError(
            f"Browser access to '{host}' is blocked. Allowed sites: "
            "ChatGPT/OpenAI, WhatsApp, Spotify, and YouTube."
        )
    return raw
