"""Open approved websites in ELYSIA's isolated profile or personal Chrome."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import Any, Dict
from urllib.parse import quote, urlsplit

from ..browser_policy import reject_sensitive_adult_content, validate_browser_url
from ..registry import ToolError, register
from .browser import open_managed_url

# Named shortcuts the model can request by friendly name.
SITE_URLS: Dict[str, str] = {
    "youtube": "https://www.youtube.com",
    "youtube studio": "https://studio.youtube.com",
    "studio": "https://studio.youtube.com",
    "whatsapp": "https://web.whatsapp.com",
    "chatgpt": "https://chatgpt.com",
    "openai": "https://chat.openai.com",
}


def _normalize_url(raw: str) -> str:
    url = raw.strip()
    if not url:
        raise ToolError("Empty URL.")
    if "://" not in url:
        # Treat bare "youtube.com" as https://youtube.com
        url = "https://" + url
    return url


def open_url(url: str) -> str:
    """Open YouTube in personal Chrome and other allowed sites in ELYSIA's profile."""
    normalized = validate_browser_url(_normalize_url(url))
    if _is_youtube_url(normalized):
        return open_personal_chrome_url(normalized)
    return open_managed_url(normalized)


def _is_youtube_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return (
        host == "youtube.com"
        or host.endswith(".youtube.com")
        or host == "youtu.be"
    )


def _personal_chrome_executable() -> str:
    if sys.platform == "win32":
        candidates = [
            os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"), "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"), "Google", "Chrome", "Application", "chrome.exe"),
            os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        ]
        return next((path for path in candidates if os.path.isfile(path)), "")
    if sys.platform == "darwin":
        path = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        return path if os.path.isfile(path) else ""
    return shutil.which("google-chrome-stable") or shutil.which("google-chrome") or ""


def open_personal_chrome_url(raw_url: str) -> str:
    """Open an allowlisted YouTube URL in normal Chrome without attaching to its profile."""
    url = validate_browser_url(_normalize_url(raw_url))
    if not _is_youtube_url(url):
        raise ToolError("Only YouTube URLs can be opened in personal Chrome.")
    executable = _personal_chrome_executable()
    if not executable:
        raise ToolError("Google Chrome was not found; YouTube was not opened.")
    try:
        subprocess.Popen([executable, "--new-tab", url], close_fds=True)
    except OSError as e:
        raise ToolError(f"Could not open YouTube in personal Chrome: {e}") from e
    return url


@register("openWebsite")
def open_website(args: Dict[str, Any]) -> Dict[str, Any]:
    name = args.get("name")
    url = args.get("url")
    reject_sensitive_adult_content(str(name or ""), str(url or ""))
    if name and not url:
        key = str(name).strip().lower()
        if key in SITE_URLS:
            url = SITE_URLS[key]
        else:
            # Treat the name itself as a domain if it looks like one.
            url = str(name)
    if not url and not name:
        raise ToolError("Provide 'name' (e.g. 'youtube') or 'url'.")
    resolved = open_url(url or str(name))
    profile = "personal Chrome" if _is_youtube_url(resolved) else "ELYSIA's isolated Chrome profile"
    return {"result": f"Opened {resolved} in {profile}."}


# Expose for sibling modules (tools_search).
def _build_search_url(engine: str, query: str) -> str:
    q = quote(query)
    if engine != "youtube":
        raise ToolError("Only YouTube search is enabled in the scoped browser.")
    return f"https://www.youtube.com/results?search_query={q}"


__all__ = ["open_website", "open_url", "SITE_URLS", "_build_search_url"]
