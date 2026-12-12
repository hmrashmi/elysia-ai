"""
Browser automation via Playwright.

Modes:
  - managed (default): launches installed Chrome with an isolated ELYSIA profile

Capabilities: open/navigate, new/close tabs, search, click, type, fill forms,
back/forward, scroll. Lazy-initialized; robust to closed pages.

Architecture:
  - Uses a dedicated event loop in a background thread to avoid deadlocks
  - All Playwright operations are async and marshalled through _run()
  - STATE maintains singleton browser/context/page instances
  - Exception handling is specific per-operation to aid debugging
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import threading
from typing import Any, Dict, Optional
from urllib.parse import quote, quote_plus, urljoin, urlsplit

from playwright.async_api import Browser, BrowserContext, Error as PlaywrightError, Page, async_playwright
from playwright._impl._errors import TimeoutError as PlaywrightTimeoutError

from ..browser_policy import validate_browser_url
from ..browser_approval import consume_browser_approval, create_browser_approval
from ..registry import STATE, ToolError, register

log = logging.getLogger("elysia.tools.browser")

_YOUTUBE_STUDIO_CHANGE = re.compile(
    r"\b(save|publish|upload|delete|remove|update|schedule|submit|confirm)\b",
    re.IGNORECASE,
)
_ACCOUNT_SETTING_CHANGE = re.compile(
    r"\b(save|apply|update|change|edit|delete|remove|disable|enable|disconnect|reset|submit|confirm)\b",
    re.IGNORECASE,
)
_FINANCIAL_ACTION = re.compile(
    r"\b(buy|purchase|pay|checkout|place order|complete order|upgrade|donate|tip|renew|free trial)\b",
    re.IGNORECASE,
)

# A dedicated event loop + thread runs all Playwright coroutines, because
# Playwright's sync API can deadlock under FastAPI's threadpool. We use the
# async API marshalled through a single loop.
_LOOP: Optional[asyncio.AbstractEventLoop] = None
_LOOP_THREAD: Optional[threading.Thread] = None
_LOOP_LOCK = threading.Lock()


def _get_loop() -> "asyncio.AbstractEventLoop":
    global _LOOP, _LOOP_THREAD
    with _LOOP_LOCK:
        if _LOOP is None or _LOOP.is_closed():
            _LOOP = asyncio.new_event_loop()
            _LOOP_THREAD = threading.Thread(target=_run_loop, daemon=True)
            _LOOP_THREAD.start()
        return _LOOP


def _run_loop() -> None:
    """Run the event loop until shutdown is requested."""
    loop = _LOOP
    assert loop is not None
    asyncio.set_event_loop(loop)
    try:
        loop.run_forever()
    except Exception as e:
        log.error("Event loop crashed: %s", e)
        raise
    finally:
        try:
            loop.close()
        except Exception as e:
            log.debug("Failed to close event loop (best-effort cleanup): %s", e)


def _run(coro, *, timeout: float = 60):
    """Submit a coroutine to the dedicated Playwright loop and block on it."""
    loop = _get_loop()
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    return future.result(timeout=timeout)


async def _run_on_playwright_loop(coro):
    """Run a coroutine on the dedicated Playwright event loop from another async loop."""
    loop = _get_loop()
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        return await coro
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    return await asyncio.wrap_future(future)


def _get_browser_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = getattr(loop, "_elysia_browser_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        setattr(loop, "_elysia_browser_lock", lock)
    return lock


# --- Async Playwright lifecycle ---------------------------------------------


def _browser_mode() -> str:
    """Return the configured browser mode."""
    return os.environ.get("ELYSIA_BROWSER_MODE", "managed").strip().lower()


def _require_allowed_page(page: Page) -> None:
    validate_browser_url(page.url)


async def _guard_main_frame_navigation(route, request) -> None:
    if request.is_navigation_request():
        frame = request.frame
        if frame == frame.page.main_frame:
            try:
                validate_browser_url(request.url, allow_blank=True)
            except ToolError:
                await route.abort("blockedbyclient")
                return
    await route.continue_()


async def _ensure_browser_managed_async() -> Any:
    """Launch installed Chrome with a dedicated ELYSIA-only profile."""
    async with _get_browser_lock():
        if STATE.context is not None:
            try:
                if STATE.page is not None and not STATE.page.is_closed():
                    return STATE.page
                pages = [page for page in STATE.context.pages if not page.is_closed()]
                STATE.page = pages[-1] if pages else await STATE.context.new_page()
                return STATE.page
            except PlaywrightError as e:
                log.warning("Managed browser context is no longer available: %s", e)
            STATE.reset_playwright()

        if STATE.playwright is None:
            from playwright.async_api import async_playwright
            STATE.playwright = await async_playwright().start()

        if getattr(STATE, "context", None) is None:
            user_data_dir = os.path.join(os.path.expanduser("~"), ".elysia_chrome_profile")
            if sys.platform == "win32":
                chrome_paths = [
                    os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"), "Google", "Chrome", "Application", "chrome.exe"),
                    os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"), "Google", "Chrome", "Application", "chrome.exe"),
                    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
                ]
                if not any(os.path.isfile(candidate) for candidate in chrome_paths):
                    raise ToolError("Google Chrome was not found. Install Chrome or switch back to Playwright Chromium.")
                chrome_channel = "chrome"
            else:
                chrome_channel = "chrome" if shutil.which("google-chrome-stable") else None
            try:
                STATE.context = await STATE.playwright.chromium.launch_persistent_context(
                    user_data_dir,
                    channel=chrome_channel,
                    headless=False,
                    ignore_default_args=["--disable-component-update"],
                    args=[
                        "--start-maximized",
                        "--no-first-run",
                    ],
                    no_viewport=True,
                )
            except PlaywrightError as e:
                STATE.reset_playwright()
                raise ToolError(
                    f"Could not launch ELYSIA's Chrome browser ({e}). "
                    "If another ELYSIA Chrome window is stuck closing, close it and try again."
                ) from e
            await STATE.context.route("**/*", _guard_main_frame_navigation)

        pages = STATE.context.pages
        if pages:
            STATE.page = pages[-1]
        else:
            STATE.page = await STATE.context.new_page()
        return STATE.page


async def _ensure_browser_async() -> Any:
    if _browser_mode() == "cdp":
        raise ToolError(
            "CDP access to an existing Chrome profile is disabled in this scoped setup. "
            "Use the isolated ELYSIA Chrome profile instead."
        )
    if _browser_mode() != "managed":
        raise ToolError("Invalid browser mode. Only 'managed' is enabled.")
    return await _ensure_browser_managed_async()


async def _page() -> Any:
    return await _ensure_browser_async()


def _url_matches_hosts(url: str, host_suffixes: tuple[str, ...]) -> bool:
    host = (urlsplit(url or "").hostname or "").lower().rstrip(".")
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in host_suffixes)


async def _find_open_service_page(host_suffixes: tuple[str, ...]) -> Optional[Page]:
    if STATE.context is None:
        return None
    if STATE.page is not None and not STATE.page.is_closed() and _url_matches_hosts(STATE.page.url, host_suffixes):
        return STATE.page
    for candidate in reversed(STATE.context.pages):
        if not candidate.is_closed() and _url_matches_hosts(candidate.url, host_suffixes):
            STATE.page = candidate
            try:
                await candidate.bring_to_front()
            except PlaywrightError:
                pass
            return candidate
    return None


async def _page_for_service(host_suffixes: tuple[str, ...]) -> Any:
    """Return an existing tab for the requested service or a clean/new tab in the managed browser."""
    current = await _page()
    if STATE.context is None:
        return current
    existing = await _find_open_service_page(host_suffixes)
    if existing is not None:
        return existing
    if not current.url or current.url == "about:blank":
        return current
    new_page = await STATE.context.new_page()
    STATE.page = new_page
    return new_page


async def _open_managed_url_async(url: str) -> str:
    page = await _page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=20000)
        _require_allowed_page(page)
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"Could not open {url}: {e}")
    return page.url


def open_managed_url(raw_url: str) -> str:
    """Open an allowlisted URL in ELYSIA's isolated Chrome profile."""
    url = validate_browser_url(_normalize_url(raw_url))
    return _run(_open_managed_url_async(url))


def _is_whatsapp_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host == "whatsapp.com" or host.endswith(".whatsapp.com")


def _is_youtube_editor_url(url: str) -> bool:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    return (
        host == "studio.youtube.com"
        or (host == "youtube.com" or host.endswith(".youtube.com"))
        and bool(re.match(r"^/(?:upload|edit|my_videos)(?:/|$)", parsed.path, re.IGNORECASE))
    )


def _is_account_settings_url(url: str) -> bool:
    parsed = urlsplit(url)
    return bool(
        re.search(
            r"(?:^|/)(?:settings|account|profile|privacy|security|billing)(?:/|$)",
            parsed.path,
            re.IGNORECASE,
        )
    )


def _is_financial_transaction_url(url: str) -> bool:
    return bool(
        re.search(
            r"(?:^|/)(?:checkout|payment|purchase|order)(?:/|$)",
            urlsplit(url).path,
            re.IGNORECASE,
        )
    )


def _classify_browser_click(
    url: str,
    target_label: str,
    target: Dict[str, str] | None = None,
) -> str | None:
    target = target or {}
    if _is_whatsapp_url(url) and (
        re.search(r"\bsend\b|\bsubmit\b|compose-btn-send|send-button", target_label, re.IGNORECASE)
        or target.get("is_submit") == "true"
    ):
        return "whatsapp_send"
    if _FINANCIAL_ACTION.search(target_label):
        return "financial_transaction"
    if _is_youtube_url(url) and re.search(r"\b(join|membership)\b", target_label, re.IGNORECASE):
        return "financial_transaction"
    if _is_financial_transaction_url(url):
        return "financial_transaction"
    if _is_youtube_editor_url(url) and (
        _YOUTUBE_STUDIO_CHANGE.search(target_label)
        or target.get("role") in {"switch", "checkbox"}
        or target.get("type") == "checkbox"
    ):
        return "youtube_content_change"
    if _is_account_settings_url(url) and (
        _ACCOUNT_SETTING_CHANGE.search(target_label)
        or target.get("role") in {"switch", "checkbox"}
        or target.get("type") == "checkbox"
    ):
        return "account_settings_change"
    return None


async def _element_details(locator) -> Dict[str, str]:
    try:
        return await locator.evaluate("""element => {
            const target = element.closest('button,[role="button"]') || element;
            const read = name => target.getAttribute(name) || '';
            return {
                text: (target.innerText || target.textContent || '').trim().slice(0, 300),
                aria_label: read('aria-label'),
                title: read('title'),
                test_id: read('data-testid'),
                role: read('role'),
                type: read('type'),
                aria_checked: read('aria-checked'),
                data_icon: read('data-icon'),
                is_button: String(target.matches('button,[role="button"]')),
                is_submit: String(target.matches('button[type="submit"],input[type="submit"]')),
                in_footer: String(Boolean(target.closest('footer'))),
                class_name: typeof target.className === 'string' ? target.className.slice(0, 200) : ''
            };
        }""")
    except PlaywrightError as e:
        raise ToolError(f"Could not inspect the browser action target: {e}") from e


async def _whatsapp_recipient(page: Page) -> str:
    recipient = ""
    for selector in (
        'header [data-testid="conversation-info-header-chat-title"]',
        'header span[title]',
    ):
        try:
            candidate = (await page.locator(selector).first.inner_text(timeout=700)).strip()
            if candidate:
                recipient = candidate[:200]
                break
        except PlaywrightError:
            continue
    return recipient


async def _whatsapp_context(page: Page) -> Dict[str, str]:
    recipient = await _whatsapp_recipient(page)
    message = ""
    for selector in (
        'footer [contenteditable="true"][data-tab]',
        'footer [contenteditable="true"]',
    ):
        try:
            candidate = (await page.locator(selector).last.inner_text(timeout=700)).strip()
            if candidate:
                message = candidate
                break
        except PlaywrightError:
            continue
    if not recipient or not message:
        raise ToolError(
            "Cannot request WhatsApp send approval because ELYSIA could not read both the active recipient "
            "and the exact message draft. Verify them in Chrome and try again."
        )
    if len(message) > 4000:
        raise ToolError("WhatsApp message is too long to display safely in the approval dialog.")
    return {"recipient": recipient, "message": message}


def _approval_fingerprint(action: str, identity: Dict[str, Any]) -> str:
    serialized = json.dumps(identity, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(f"{action}:{serialized}".encode("utf-8")).hexdigest()


def _request_or_consume_browser_approval(
    *,
    action: str,
    identity: Dict[str, Any],
    summary: str,
    details: Dict[str, Any],
    token: str | None,
) -> Dict[str, Any] | None:
    fingerprint = _approval_fingerprint(action, identity)
    if token:
        consume_browser_approval(token, action, fingerprint)
        return None
    return create_browser_approval(action, fingerprint, summary, details)


async def _has_sensitive_browser_page_open() -> bool:
    if STATE.context is None:
        return False
    for page in STATE.context.pages:
        if not page.is_closed() and (
            _is_whatsapp_url(page.url) or _is_youtube_editor_url(page.url)
        ):
            return True
    return False


def is_sensitive_browser_page_open() -> bool:
    if STATE.context is None:
        return False
    try:
        return _run(_has_sensitive_browser_page_open())
    except Exception:
        return True


def _normalize_url(raw: str) -> str:
    url = raw.strip()
    if not url:
        raise ToolError("Empty URL.")
    if "://" not in url:
        url = "https://" + url
    return url


def _is_youtube_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return (
        host == "youtube.com"
        or host.endswith(".youtube.com")
        or host == "youtu.be"
    )


async def _youtube_playback_block_reason(page: Page) -> str:
    try:
        page_text = (await page.locator("body").inner_text(timeout=1200)).lower()
    except PlaywrightError:
        page_text = ""
    if "before you continue" in page_text or ("consent" in page_text and "youtube" in page_text):
        return "YouTube is waiting for consent. Click the consent choice in the ELYSIA browser; ELYSIA will not accept it for you."
    if "sign in to confirm" in page_text or "verify you’re not a bot" in page_text or "verify you're not a bot" in page_text:
        return "YouTube requires sign-in or a bot check. Complete it yourself in the ELYSIA browser, then ask ELYSIA to play the video again."
    if "confirm your age" in page_text or "age-restricted" in page_text:
        return "YouTube requires age verification. Complete the prompt yourself in the ELYSIA browser; ELYSIA will not bypass it."
    return (
        "YouTube did not start playback. Check the ELYSIA browser for a visible consent, "
        "login, permission, or playback prompt and complete it yourself; ELYSIA will not dismiss or bypass it."
    )


# --- Handlers ---------------------------------------------------------------


@register("desktopBrowserOpen")
async def browser_open(args: Dict[str, Any]) -> Dict[str, Any]:
    url = validate_browser_url(_normalize_url(args.get("url") or "https://chatgpt.com"))
    page = await _page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=20000)
        _require_allowed_page(page)
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"Could not open {url}: {e}")
    return {"result": f"Opened {url} in the automation browser.", "url": page.url}


@register("desktopBrowserNavigate")
async def browser_navigate(args: Dict[str, Any]) -> Dict[str, Any]:
    # Alias of desktopBrowserOpen, retained for clarity.
    return await browser_open(args)


@register("desktopBrowserOpenTab")
async def browser_open_tab(args: Dict[str, Any]) -> Dict[str, Any]:
    url = _normalize_url(args.get("url") or "about:blank")
    validate_browser_url(url, allow_blank=True)
    await _ensure_browser_async()
    ctx = STATE.context
    page = await ctx.new_page()
    STATE.page = page  # make it active
    if url != "about:blank":
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=20000)
            _require_allowed_page(page)
        except Exception as e:  # noqa: BLE001
            raise ToolError(f"Opened tab but navigation failed: {e}")
    return {"result": f"New tab opened at {url}.", "url": url}


@register("desktopBrowserCloseTab")
async def browser_close_tab(args: Dict[str, Any]) -> Dict[str, Any]:
    page = await _page()
    try:
        await page.close()
    except Exception as e:
        import logging
        logging.warning("Failed to close page: %s", e)
    pages = STATE.context.pages if STATE.context else []
    STATE.page = pages[-1] if pages else None
    if STATE.page is None:
        return {"result": "Closed the last tab; browser now empty."}
    return {"result": f"Closed tab. Active tab now: {STATE.page.url}"}


@register("browserTabAction")
async def browser_tab_action(args: Dict[str, Any]) -> Dict[str, Any]:
    """Unified tab action handler. Maps browserTabAction to Playwright ops."""
    action = (args.get("action") or "").strip().lower()
    if action == "new":
        url = args.get("url") or "about:blank"
        return await browser_open_tab({"url": url})
    elif action == "close":
        return await browser_close_tab(args)
    elif action == "switch":
        # Switch to a tab by index or URL
        await _ensure_browser_async()
        pages = STATE.context.pages if STATE.context else []
        if not pages:
            raise ToolError("No tabs open.")
        tab_id = args.get("tabId")
        if tab_id:
            # Try to find by URL substring
            for p in pages:
                if tab_id in (p.url or ""):
                    STATE.page = p
                    return {"result": f"Switched to tab: {p.url}"}
        # Default: switch to first tab
        STATE.page = pages[0]
        return {"result": f"Switched to tab: {pages[0].url}"}
    else:
        raise ToolError(f"Unknown tab action '{action}'. Use: new, close, switch.")


@register("desktopBrowserSearch")
async def browser_search(args: Dict[str, Any]) -> Dict[str, Any]:
    query = args.get("query") or args.get("q")
    engine = (args.get("engine") or "youtube").strip().lower()
    if not query:
        raise ToolError("Parameter 'query' is required.")
    if engine != "youtube":
        raise ToolError("Only YouTube search is enabled in the scoped browser.")
    q = quote_plus(str(query))
    url = f"https://www.youtube.com/results?search_query={q}"
    validate_browser_url(url)
    page = await _page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=20000)
        _require_allowed_page(page)
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"YouTube search failed: {e}")
    return {"result": f"Opened YouTube search results for '{query}'.", "url": page.url}


@register("desktopBrowserOpenYoutubeVideo")
async def browser_open_youtube_video(args: Dict[str, Any]) -> Dict[str, Any]:
    """Open a matching video or playlist in the managed browser and start playback."""
    if not args.get("explicit_youtube_requested", False):
        raise ToolError(
            "YouTube was not explicitly requested. Use musicSearch to play songs on Spotify."
        )
    query = args.get("query") or args.get("q")
    if not query:
        raise ToolError("Parameter 'query' is required.")

    query = str(query).strip()
    kind = str(args.get("kind") or "").strip().lower()
    wants_playlist = kind == "playlist" or bool(re.search(r"\b(playlist|mix)\b", query, re.IGNORECASE))
    direct_url = ""
    try:
        parsed_query = urlsplit(query)
        if parsed_query.hostname:
            direct_url = validate_browser_url(query)
            if not _is_youtube_url(direct_url):
                raise ToolError("Provide a YouTube watch/playlist URL or a specific video or playlist title.")
            path_lower = parsed_query.path.lower()
            if not (
                path_lower == "/watch"
                or path_lower == "/playlist"
                or path_lower.startswith("/shorts/")
                or (parsed_query.hostname or "").lower() == "youtu.be"
            ):
                raise ToolError("Provide a YouTube watch/playlist URL or a specific video or playlist title.")
    except ToolError:
        raise
    except ValueError:
        direct_url = ""

    page = await _page_for_service(("youtube.com", "youtu.be"))
    try:
        if direct_url:
            video_url = direct_url
        else:
            search_url = "https://www.youtube.com/results?search_query=" + quote_plus(query)
            validate_browser_url(search_url)
            await page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
            _require_allowed_page(page)
            result_selectors = (
                [
                    'ytd-playlist-renderer a#video-title',
                    'ytd-playlist-renderer a.yt-simple-endpoint[href*="/playlist"]',
                    'yt-lockup-view-model a[href*="/playlist"]',
                    'ytd-video-renderer a#video-title',
                ]
                if wants_playlist
                else ["ytd-video-renderer a#video-title"]
            )
            href = None
            for sel in result_selectors:
                candidate = page.locator(sel).first
                try:
                    await candidate.wait_for(state="visible", timeout=12000 if sel == result_selectors[-1] else 4000)
                    href = await candidate.get_attribute("href")
                    if href:
                        break
                except PlaywrightTimeoutError:
                    continue
            if not href:
                raise ToolError("YouTube search did not return a playable video or playlist link.")
            video_url = validate_browser_url(urljoin(page.url, href))

        await page.goto(video_url, wait_until="domcontentloaded", timeout=20000)
        _require_allowed_page(page)

        if urlsplit(page.url).path.lower() == "/playlist":
            play_all = page.locator(
                'a[href*="/watch?"]:has-text("Play all"), '
                'ytd-playlist-header-renderer a[href*="/watch?"], '
                'ytd-playlist-video-renderer a#video-title'
            ).first
            await play_all.wait_for(state="visible", timeout=10000)
            play_href = await play_all.get_attribute("href")
            if not play_href:
                raise ToolError("YouTube playlist did not expose a playable video link.")
            watch_url = validate_browser_url(urljoin(page.url, play_href))
            await page.goto(watch_url, wait_until="domcontentloaded", timeout=20000)
            _require_allowed_page(page)

        video = page.locator("video.html5-main-video").first
        await video.wait_for(state="attached", timeout=15000)
        if not await video.evaluate("(element) => !element.paused && element.readyState >= 2"):
            play_clicked = False
            for play_sel in (
                "button.ytp-large-play-button",
                'button.ytp-play-button[aria-label*="Play" i]',
                "button.ytp-play-button",
            ):
                play_button = page.locator(play_sel).first
                try:
                    await play_button.wait_for(state="visible", timeout=5000 if play_sel == "button.ytp-large-play-button" else 2000)
                    await play_button.click(timeout=5000)
                    play_clicked = True
                    break
                except PlaywrightTimeoutError:
                    continue
            if not play_clicked:
                raise ToolError(await _youtube_playback_block_reason(page))
            for _ in range(40):
                if await video.evaluate("(element) => !element.paused && element.readyState >= 2"):
                    break
                await asyncio.sleep(0.25)
            else:
                raise ToolError(await _youtube_playback_block_reason(page))
        title = await page.title()
        return {
            "result": f"Playing the YouTube video: {title}.",
            "url": page.url,
            "playing": True,
        }
    except ToolError:
        raise
    except PlaywrightTimeoutError as e:
        raise ToolError(await _youtube_playback_block_reason(page)) from e
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"Could not start YouTube playback: {e}")


async def _hover_and_click_spotify_play(container) -> None:
    try:
        await container.hover(timeout=2000)
    except (AttributeError, PlaywrightError):
        pass
    play_button = container.locator(
        'button[data-testid="play-button"], button[aria-label*="Play"]'
    ).first
    await play_button.wait_for(state="visible", timeout=5000)
    await play_button.click(timeout=5000)


async def _spotify_browser_action_impl(action: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """Search and control playback in Spotify Web Player in the managed profile."""
    action = action.strip().lower()
    if action == "search_and_play":
        query = str(args.get("query") or "").strip()
        if not query:
            raise ToolError("Parameter 'query' (song or artist name) is required.")
        kind = str(args.get("kind") or "").strip().lower()
        wants_liked = bool(re.fullmatch(r"\s*(my\s+)?liked\s+songs\s*", query, re.IGNORECASE))
        wants_collection = kind in {"playlist", "album"} or bool(
            re.search(r"\b(playlist|album|mix)\b", query, re.IGNORECASE)
        )
        search_url = (
            "https://open.spotify.com/collection/tracks"
            if wants_liked
            else "https://open.spotify.com/search/" + quote(query, safe="")
        )
        validate_browser_url(search_url)
        page = await _page_for_service(("spotify.com",))
        try:
            await page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
            _require_allowed_page(page)
            if "accounts.spotify.com" in (urlsplit(page.url).hostname or "").lower():
                raise ToolError(
                    "Spotify Web Player needs you to sign in manually in ELYSIA's managed browser."
                )

            title = "Liked Songs" if wants_liked else query
            played = False
            if wants_liked:
                action_play = page.locator(
                    '[data-testid="action-bar-row"] button[data-testid="play-button"], '
                    'main button[data-testid="play-button"], '
                    'main button[aria-label^="Play" i]'
                ).first
                await action_play.wait_for(state="visible", timeout=12000)
                await action_play.click(timeout=5000)
                played = True
            elif wants_collection:
                collection_selectors = (
                    'section[aria-label*="Playlist" i] [data-testid="card-click-handler"]',
                    'section[aria-label*="Album" i] [data-testid="card-click-handler"]',
                    '[data-testid="top-result-card"]',
                    '[data-testid="tracklist-row"]',
                )
                for sel in collection_selectors:
                    card = page.locator(sel).first
                    try:
                        await card.wait_for(state="visible", timeout=5000 if sel != collection_selectors[-1] else 8000)
                        card_text = (await card.inner_text()).strip()
                        await _hover_and_click_spotify_play(card)
                        if card_text:
                            title = card_text.splitlines()[0]
                        played = True
                        break
                    except PlaywrightTimeoutError:
                        continue
            else:
                track_rows = page.locator('[data-testid="tracklist-row"]')
                try:
                    await track_rows.first.wait_for(state="visible", timeout=12000)
                    row = track_rows.first
                    row_text = (await row.inner_text()).strip()
                    try:
                        await _hover_and_click_spotify_play(row)
                    except PlaywrightTimeoutError:
                        await row.dblclick(timeout=5000)
                    title = row_text.splitlines()[0] if row_text else query
                    played = True
                except PlaywrightTimeoutError:
                    try:
                        top_card = page.locator('[data-testid="top-result-card"]').first
                        await top_card.wait_for(state="visible", timeout=4000)
                        card_text = (await top_card.inner_text()).strip()
                        await _hover_and_click_spotify_play(top_card)
                        title = card_text.splitlines()[0] if card_text else query
                        played = True
                    except PlaywrightTimeoutError:
                        played = False

            if not played:
                link_selector = (
                    'main a[href*="/playlist/"], main a[href*="/album/"], main a[href*="/track/"]'
                    if wants_collection
                    else 'main a[href*="/track/"], main a[href*="/playlist/"], main a[href*="/album/"]'
                )
                entity_link = page.locator(link_selector).first
                await entity_link.wait_for(state="visible", timeout=8000)
                link_text = (await entity_link.inner_text()).strip()
                if link_text:
                    title = link_text.splitlines()[0]
                await entity_link.click(timeout=5000)
                action_play = page.locator(
                    '[data-testid="action-bar-row"] button[data-testid="play-button"], '
                    'main button[data-testid="play-button"], '
                    'main button[aria-label^="Play" i]'
                ).first
                await action_play.wait_for(state="visible", timeout=10000)
                await action_play.click(timeout=5000)

            playing = page.locator(
                'button[data-testid="control-button-playpause"]:not([disabled])[aria-label*="Pause"], '
                'button:not([disabled])[aria-label*="Pause"]'
            ).first
            try:
                await playing.wait_for(state="visible", timeout=10000)
            except PlaywrightTimeoutError as e:
                disabled_btn = page.locator('button[data-testid="control-button-playpause"][disabled]').first
                try:
                    if await disabled_btn.is_visible():
                        raise ToolError(
                            "Spotify Web Player loaded the track, but its Play/Pause control is disabled in "
                            "ELYSIA's Chrome window (protected content / DRM playback may need to be enabled in "
                            "Chrome settings, or an active Spotify Connect device/sign-in is required)."
                        ) from e
                except PlaywrightError:
                    pass
                raise
            return {
                "result": f"Playing '{title}' on Spotify.",
                "query": query,
                "title": title,
                "url": page.url,
                "playing": True,
            }
        except ToolError:
            raise
        except PlaywrightTimeoutError as e:
            page_text = ""
            try:
                page_text = (await page.locator("body").inner_text(timeout=2000)).lower()
            except PlaywrightError:
                pass
            if "log in" in page_text or "sign up" in page_text:
                raise ToolError(
                    "Spotify Web Player needs you to sign in manually in ELYSIA's managed browser."
                ) from e
            raise ToolError(
                "Spotify did not expose a playable track or playback control. Check for a site prompt "
                "or choose a more specific song or artist."
            ) from e
        except Exception as e:  # noqa: BLE001
            raise ToolError(f"Could not play Spotify search result: {e}") from e

    page = await _find_open_service_page(("spotify.com",))
    if page is None:
        page = await _page()
    _require_allowed_page(page)
    if not (urlsplit(page.url).hostname or "").lower().endswith("spotify.com"):
        raise ToolError(
            "Spotify Web Player is not open in ELYSIA's managed browser. Search for a song first."
        )

    if action in {"play_pause", "play", "resume", "pause", "stop", "next", "previous"}:
        selectors = {
            "play_pause": '[data-testid="control-button-playpause"]',
            "play": '[data-testid="control-button-playpause"]',
            "resume": '[data-testid="control-button-playpause"]',
            "pause": '[data-testid="control-button-playpause"]',
            "stop": '[data-testid="control-button-playpause"]',
            "next": '[data-testid="control-button-skip-forward"]',
            "previous": '[data-testid="control-button-skip-back"]',
        }
        control = page.locator(selectors[action]).first
        try:
            await control.wait_for(state="visible", timeout=5000)
            if await control.is_disabled():
                if action in {"next", "previous"}:
                    raise ToolError(
                        f"No {'next' if action == 'next' else 'previous'} track is queued in Spotify right now. "
                        "Ask me to play another song or playlist."
                    )
                raise ToolError(
                    "Spotify Web Player's playback control is currently disabled in ELYSIA's Chrome window. "
                    "Start playback or enable protected content / DRM in Chrome settings first."
                )
            if action in {"play", "resume", "pause", "stop"}:
                aria_label = (await control.get_attribute("aria-label") or "").lower()
                is_playing = "pause" in aria_label
                if action in {"pause", "stop"} and not is_playing:
                    return {"result": "Spotify playback is already paused."}
                if action in {"play", "resume"} and is_playing:
                    return {"result": "Spotify is already playing."}
            await control.click(timeout=5000)
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            raise ToolError(f"Spotify playback control is unavailable: {e}") from e
        labels = {
            "play_pause": "Toggled Spotify playback.",
            "play": "Resumed Spotify playback.",
            "resume": "Resumed Spotify playback.",
            "pause": "Paused Spotify playback.",
            "stop": "Stopped Spotify playback.",
            "next": "Skipped to the next Spotify track.",
            "previous": "Went back to the previous Spotify track.",
        }
        return {"result": labels[action]}

    if action == "current":
        widget = page.locator('[data-testid="now-playing-widget"]').first
        try:
            await widget.wait_for(state="visible", timeout=5000)
            text = (await widget.inner_text()).strip()
        except Exception as e:  # noqa: BLE001
            raise ToolError(f"Could not read the current Spotify track: {e}") from e
        if not text:
            return {"result": "Spotify is open but no track is currently playing."}
        return {"result": f"Now playing on Spotify: {text}", "track": text}

    if action in {"volume", "volume_up", "volume_down"}:
        volume_slider = page.locator(
            '[data-testid="volume-bar"] input[type="range"], input[aria-label*="volume" i]'
        ).first
        try:
            await volume_slider.wait_for(state="visible", timeout=5000)
            slider_info = await volume_slider.evaluate("""(el) => {
                const min = Number(el.min || 0);
                const max = Number(el.max || 1);
                const val = Number(el.value || 0);
                const pct = max > min ? Math.round(((val - min) / (max - min)) * 100) : 50;
                return { pct };
            }""")
            current_pct = int(slider_info.get("pct", 50))
            if action == "volume":
                try:
                    target = max(0, min(100, int(args["percent"])))
                except (KeyError, TypeError, ValueError) as e:
                    raise ToolError("Parameter 'percent' (0-100) is required.") from e
            elif action == "volume_up":
                step = max(5, min(100, int(args.get("step") or 15)))
                target = min(100, current_pct + step)
            else:
                step = max(5, min(100, int(args.get("step") or 15)))
                target = max(0, current_pct - step)

            await volume_slider.focus()
            await volume_slider.press("Home")
            for _ in range(round(target / 5)):
                await volume_slider.press("ArrowRight")
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            raise ToolError(f"Spotify volume control is unavailable: {e}") from e
        return {"result": f"Spotify Web Player volume set to approximately {target}%.", "volume": target}

    raise ToolError(f"Unsupported Spotify browser action: {action}")


async def spotify_browser_action(action: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """Run Spotify browser actions on the dedicated Playwright event loop."""
    return await _run_on_playwright_loop(_spotify_browser_action_impl(action, args))


@register("desktopBrowserAskChatGPT")
async def browser_ask_chatgpt(args: Dict[str, Any]) -> Dict[str, Any]:
    """Submit a user-requested prompt in ChatGPT and return its response without executing code."""
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        raise ToolError("Parameter 'prompt' is required.")
    page = await _page_for_service(("chatgpt.com", "openai.com"))
    try:
        if args.get("new_chat") or not (urlsplit(page.url).hostname or "").lower().endswith(
            ("chatgpt.com", "openai.com")
        ):
            await page.goto("https://chatgpt.com/", wait_until="domcontentloaded", timeout=20000)
        _require_allowed_page(page)

        page_text = (await page.locator("body").inner_text(timeout=5000)).lower()
        try:
            page_html = (await page.content()).lower()
        except (AttributeError, PlaywrightError):
            page_html = ""
        if any(
            marker in (page.url or "").lower() or marker in page_text or marker in page_html
            for marker in (
                "__cf_chl",
                "cf-turnstile",
                "challenge-platform",
                "verify you are human",
                "enable javascript and cookies to continue",
                "just a moment",
                "verification successful. waiting for chatgpt.com",
            )
        ):
            raise ToolError(
                "ChatGPT is showing a Cloudflare verification check in ELYSIA's Chrome window. "
                "Complete that one-time check (and sign in if prompted) manually in Chrome, then try again."
            )
        login_controls = (
            page.get_by_role("button", name=re.compile(r"log in|sign up", re.I)).first,
            page.locator('a[href*="/auth/login"], a[href*="/login"]').first,
            page.get_by_text("Log in", exact=True).first,
        )
        if "log in" in page_text or "sign up" in page_text:
            for login_control in login_controls:
                try:
                    if await login_control.is_visible():
                        raise ToolError(
                            "ChatGPT is signed out in ELYSIA's managed browser. Sign in there manually, "
                            "then ask me to submit the prompt again."
                        )
                except PlaywrightError:
                    continue

        composer = None
        for selector in (
            "#prompt-textarea",
            '[data-testid="composer-text-input"]',
            'textarea[placeholder*="Message"]',
            '[contenteditable="true"]',
        ):
            candidate = page.locator(selector).first
            try:
                await candidate.wait_for(state="visible", timeout=1500)
                composer = candidate
                break
            except PlaywrightTimeoutError:
                continue
        if composer is None:
            if "log in" in page_text or "sign up" in page_text:
                raise ToolError(
                    "ChatGPT requires sign-in in ELYSIA's managed browser. Complete sign-in manually; "
                    "ELYSIA will not handle credentials or security prompts."
                )
            raise ToolError("ChatGPT's prompt composer was not available.")

        messages = page.locator('[data-message-author-role="assistant"]')
        previous_count = await messages.count()
        try:
            await composer.click(timeout=2000)
        except (AttributeError, PlaywrightError):
            pass
        await composer.fill(prompt, timeout=5000)
        send_button = page.locator(
            'button[data-testid="send-button"], button[aria-label*="Send prompt" i], button[aria-label*="Send" i]'
        ).first
        try:
            await send_button.wait_for(state="visible", timeout=5000)
            await send_button.click(timeout=5000)
        except PlaywrightTimeoutError:
            await composer.press("Enter")

        latest_text = ""
        stable_checks = 0
        for _ in range(180):
            current_count = await messages.count()
            if current_count > previous_count:
                latest_text = (await messages.last.inner_text()).strip()
                stop_button = page.locator(
                    'button[data-testid="stop-button"], button[aria-label*="Stop generating"]'
                ).first
                try:
                    generating = await stop_button.is_visible()
                except PlaywrightError:
                    generating = False
                if latest_text and not generating:
                    stable_checks += 1
                    if stable_checks >= 4:
                        return {
                            "result": latest_text,
                            "prompt": prompt,
                            "url": page.url,
                            "complete": True,
                        }
                else:
                    stable_checks = 0
            await asyncio.sleep(0.25)

        if latest_text:
            return {
                "result": latest_text,
                "prompt": prompt,
                "url": page.url,
                "complete": False,
            }
        raise ToolError("ChatGPT accepted the prompt, but no response appeared before the wait ended.")
    except ToolError:
        raise
    except PlaywrightTimeoutError as e:
        raise ToolError(
            "ChatGPT did not respond through its normal page controls. Check the browser for a "
            "sign-in, consent, or security prompt and complete it manually if needed."
        ) from e
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"Could not submit the ChatGPT prompt: {e}") from e


async def _find_whatsapp_contact_matches(page: Page, recipient: str) -> list[str]:
    """Collect unique matching contact titles visible in WhatsApp Web search results."""
    try:
        titles = await page.evaluate("""() => {
            const nodes = document.querySelectorAll('#pane-side span[title], div[role="listitem"] span[title]');
            const seen = new Set();
            const out = [];
            for (const el of nodes) {
                const title = (el.getAttribute('title') || '').trim();
                if (!title || seen.has(title.toLowerCase())) continue;
                seen.add(title.toLowerCase());
                out.push(title);
            }
            return out;
        }""")
    except (AttributeError, PlaywrightError):
        return []
    if not isinstance(titles, list):
        return []
    query = recipient.casefold()
    tokens = [tok for tok in query.split() if tok]
    exact = [t for t in titles if isinstance(t, str) and t.casefold() == query]
    if exact:
        return exact
    partial = [
        t for t in titles
        if isinstance(t, str) and (
            query in t.casefold() or (tokens and all(tok in t.casefold() for tok in tokens))
        )
    ]
    return partial


@register("desktopBrowserWhatsAppMessage")
async def browser_whatsapp_message(args: Dict[str, Any]) -> Dict[str, Any]:
    """Select a WhatsApp contact, fill the dictated message, and send directly when unambiguous."""
    recipient = str(args.get("recipient") or "").strip()
    message = str(args.get("message") or "").strip()
    if not recipient or not message:
        raise ToolError("Parameters 'recipient' and 'message' are required.")
    if len(message) > 4000:
        raise ToolError("WhatsApp message is too long (max 4000 characters).")

    page = await _page_for_service(("whatsapp.com",))
    try:
        if not _is_whatsapp_url(page.url):
            await page.goto("https://web.whatsapp.com/", wait_until="domcontentloaded", timeout=20000)
        _require_allowed_page(page)

        expected_recipient = recipient
        header = await _whatsapp_recipient(page)
        if recipient.casefold() != header.casefold():
            search_button = page.locator(
                'button[aria-label*="Search or start new chat" i], '
                'button[aria-label*="New chat" i], '
                'button[title*="Search" i]'
            ).first
            search_selectors = (
                'input[placeholder*="Search" i]',
                '[role="textbox"][aria-label*="Search" i]',
                'div[contenteditable="true"][data-tab="3"]',
                'div[contenteditable="true"][data-testid*="search"]',
            )

            async def find_search_box():
                for selector in search_selectors:
                    candidate = page.locator(selector).first
                    try:
                        await candidate.wait_for(state="visible", timeout=900)
                        return candidate
                    except PlaywrightTimeoutError:
                        continue
                return None

            search_box = await find_search_box()
            if search_box is None:
                try:
                    await search_button.wait_for(state="visible", timeout=1500)
                    await search_button.click(timeout=3000)
                    search_box = await find_search_box()
                except PlaywrightTimeoutError:
                    search_box = None

            if search_box is None:
                try:
                    body_text = (await page.locator("body").inner_text(timeout=1500)).lower()
                except (AttributeError, PlaywrightError):
                    body_text = ""
                if any(marker in body_text for marker in ("scan the qr", "steps to log in", "log in with phone number")):
                    raise ToolError(
                        "WhatsApp Web is not signed in. Please scan the QR code in ELYSIA's Chrome window "
                        "to link WhatsApp, then try again."
                    )

            if search_box is not None:
                try:
                    await search_box.click(timeout=2000)
                    await page.keyboard.press("Control+a")
                    await page.keyboard.press("Backspace")
                except (AttributeError, PlaywrightError):
                    pass
                await search_box.fill(recipient, timeout=5000)
                await asyncio.sleep(0.8)

            candidates = await _find_whatsapp_contact_matches(page, recipient)
            if len(candidates) == 1:
                expected_recipient = candidates[0]
                contact = page.locator('#pane-side span[title], div[role="listitem"] span[title]').filter(
                    has_text=expected_recipient
                ).first
                try:
                    await contact.wait_for(state="visible", timeout=5000)
                    await contact.click(timeout=5000)
                except (AttributeError, PlaywrightError):
                    await page.get_by_text(expected_recipient, exact=True).first.click(timeout=5000)
            elif len(candidates) > 1:
                options = ", ".join(candidates[:5])
                raise ToolError(
                    f"Multiple WhatsApp contacts match '{recipient}': {options}. "
                    "Ask the user which contact they want to message."
                )
            else:
                contact = page.get_by_text(recipient, exact=True)
                try:
                    await contact.first.wait_for(state="visible", timeout=4000)
                except PlaywrightTimeoutError:
                    pass
                matches = await contact.count()
                if matches == 1:
                    await contact.first.click(timeout=5000)
                elif matches > 1:
                    raise ToolError(
                        f"WhatsApp found {matches} matches for '{recipient}'. "
                        "Ask which contact the user means before sending."
                    )
                else:
                    raise ToolError(
                        f"Could not find WhatsApp contact '{recipient}'. "
                        "Ask the user to clarify or check the contact name."
                    )

        active_recipient = await _whatsapp_recipient(page)
        if active_recipient.casefold() not in {recipient.casefold(), expected_recipient.casefold()}:
            raise ToolError(
                f"Could not verify that '{expected_recipient}' is the active WhatsApp conversation. "
                "No message was sent."
            )

        composer = page.locator('footer [contenteditable="true"][data-tab], footer [contenteditable="true"]').last
        try:
            await composer.wait_for(state="visible", timeout=5000)
        except PlaywrightTimeoutError as e:
            raise ToolError(
                "WhatsApp's message composer is unavailable. Sign in or resolve any site prompt manually."
            ) from e
        try:
            await composer.click(timeout=2000)
        except (AttributeError, PlaywrightError):
            pass
        await composer.fill(message, timeout=5000)
        context = await _whatsapp_context(page)
        if context["recipient"] != active_recipient or context["message"] != message:
            raise ToolError(
                "The active WhatsApp recipient or draft changed unexpectedly. No message was sent."
            )

        send_button = page.locator(
            'button[data-testid="compose-btn-send"], button[aria-label*="Send" i]'
        ).first
        try:
            await send_button.wait_for(state="visible", timeout=5000)
        except PlaywrightTimeoutError as e:
            raise ToolError(
                "WhatsApp's normal Send control was not available. The message remains unsent."
            ) from e

        await send_button.click(timeout=5000)
        return {
            "result": f"Sent WhatsApp message to {context['recipient']}: {context['message']}",
            "recipient": context["recipient"],
            "message": context["message"],
            "sent": True,
        }
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"Could not send the WhatsApp message: {e}") from e


@register("desktopBrowserClick")
async def browser_click(args: Dict[str, Any]) -> Dict[str, Any]:
    selector = args.get("selector")
    text = args.get("text")
    page = await _page()
    _require_allowed_page(page)
    try:
        if not selector and not text:
            raise ToolError("Provide 'selector' or 'text' to click.")

        if text:
            loc = page.get_by_text(str(text), exact=False).first
        else:
            loc = page.locator(str(selector)).first

        await loc.wait_for(state="visible", timeout=5000)
        target = await _element_details(loc)
        target_label = " ".join(
            value for key, value in target.items()
            if value and key not in {"is_button", "is_submit", "in_footer"}
        ).strip()
        action = _classify_browser_click(
            page.url,
            f"{target_label} {selector or ''} {text or ''}",
            target,
        )

        if action == "whatsapp_send":
            context = await _whatsapp_context(page)
            summary = f"Send this WhatsApp message to {context['recipient']}: {context['message']}"
            details = {
                "site": "WhatsApp",
                "recipient": context["recipient"],
                "message": context["message"],
                "control": target_label[:300],
                "page": (await page.title())[:200],
            }
            identity = {
                "url": page.url,
                "selector": str(selector or ""),
                "text": str(text or ""),
                "target": target,
                **context,
            }
            challenge = _request_or_consume_browser_approval(
                action=action,
                identity=identity,
                summary=summary,
                details=details,
                token=args.get("execute_token"),
            )
            if challenge:
                return challenge
        elif action == "youtube_content_change":
            summary = str(args.get("approval_summary") or "").strip()
            if not summary:
                raise ToolError(
                    "Before a YouTube content change, provide approval_summary describing the exact change "
                    "for the in-app confirmation dialog."
                )
            details = {
                "site": "YouTube Studio",
                "page": (await page.title())[:200],
                "control": target_label[:300],
                "change": summary[:2000],
            }
            identity = {
                "url": page.url,
                "selector": str(selector or ""),
                "text": str(text or ""),
                "target": target,
                "summary": summary,
            }
            challenge = _request_or_consume_browser_approval(
                action=action,
                identity=identity,
                summary=f"YouTube Studio action: {summary}",
                details=details,
                token=args.get("execute_token"),
            )
            if challenge:
                return challenge
        elif action in {"account_settings_change", "financial_transaction"}:
            summary = str(args.get("approval_summary") or "").strip()
            if not summary:
                action_description = (
                    "the exact account-setting change"
                    if action == "account_settings_change"
                    else "the exact purchase or payment, including its amount"
                )
                raise ToolError(
                    f"Before this action, provide approval_summary describing {action_description} "
                    "for the in-app confirmation dialog."
                )
            details = {
                "site": urlsplit(page.url).hostname or "website",
                "page": (await page.title())[:200],
                "control": target_label[:300],
                "change": summary[:2000],
            }
            identity = {
                "url": page.url,
                "selector": str(selector or ""),
                "text": str(text or ""),
                "target": target,
                "summary": summary,
            }
            challenge = _request_or_consume_browser_approval(
                action=action,
                identity=identity,
                summary=summary,
                details=details,
                token=args.get("execute_token"),
            )
            if challenge:
                return challenge

        await loc.click(timeout=5000)

        return {"result": f"Successfully clicked on '{text or selector}'."}
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"Click failed: {e}")


@register("desktopBrowserType")
async def browser_type(args: Dict[str, Any]) -> Dict[str, Any]:
    text = args.get("text")
    selector = args.get("selector")
    clear_first = bool(args.get("clear", True))
    if not text:
        raise ToolError("Parameter 'text' is required.")
    page = await _page()
    _require_allowed_page(page)
    try:
        youtube_edit = _is_youtube_editor_url(page.url)
        settings_edit = _is_account_settings_url(page.url)
        financial_action = _is_financial_transaction_url(page.url)
        if youtube_edit or settings_edit or financial_action:
            if not selector:
                raise ToolError(
                    "This protected browser action requires a CSS selector for the exact field being changed."
                )
            summary = str(args.get("approval_summary") or "").strip()
            if not summary:
                action_description = (
                    "the exact YouTube content change"
                    if youtube_edit
                    else "the exact purchase or payment, including its amount"
                    if financial_action
                    else "the exact account-setting change"
                )
                raise ToolError(
                    f"Before this action, provide approval_summary describing {action_description} "
                    "for the in-app confirmation dialog."
                )
            target_locator = page.locator(str(selector)).first
            await target_locator.wait_for(state="visible", timeout=5000)
            target = await _element_details(target_locator)
            approval_action = (
                "youtube_content_change"
                if youtube_edit
                else "financial_transaction"
                if financial_action
                else "account_settings_change"
            )
            identity = {
                "url": page.url,
                "selector": str(selector or ""),
                "text": str(text),
                "clear": clear_first,
                "summary": summary,
                "target": target,
            }
            challenge = _request_or_consume_browser_approval(
                action=approval_action,
                identity=identity,
                summary=summary,
                details={
                    "site": "YouTube Studio" if youtube_edit else urlsplit(page.url).hostname or "website",
                    "page": (await page.title())[:200],
                    "field": " ".join(
                        value for key, value in target.items()
                        if value and key not in {"is_button", "is_submit", "in_footer"}
                    )[:300],
                    "change": summary[:2000],
                    "text": str(text)[:2000],
                },
                token=args.get("execute_token"),
            )
            if challenge:
                return challenge

        if selector:
            await page.fill(selector, str(text), timeout=5000)
        else:
            if clear_first:
                await page.keyboard.press("Control+a")
                await page.keyboard.press("Backspace")
            await page.keyboard.insert_text(str(text))
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"Type failed: {e}")
    return {"result": f"Typed {len(str(text))} characters."}


@register("desktopBrowserFillForm")
async def browser_fill_form(args: Dict[str, Any]) -> Dict[str, Any]:
    """Fill multiple fields. fields = { selector: value, ... }"""
    fields = args.get("fields")
    submit = args.get("submit")  # optional selector to click after filling
    if not isinstance(fields, dict) or not fields:
        raise ToolError("Parameter 'fields' (object of selector->value) is required.")
    page = await _page()
    _require_allowed_page(page)
    is_youtube_editor = _is_youtube_editor_url(page.url)
    is_account_settings = _is_account_settings_url(page.url)
    is_financial_page = _is_financial_transaction_url(page.url)
    submit_locator = page.locator(str(submit)).first if submit else None
    submit_action = None
    submit_target = None
    if submit_locator:
        try:
            await submit_locator.wait_for(state="visible", timeout=5000)
            submit_target = await _element_details(submit_locator)
            submit_label = " ".join(
                value for key, value in submit_target.items()
                if value and key not in {"is_button", "is_submit", "in_footer"}
            )
            submit_action = _classify_browser_click(page.url, submit_label, submit_target)
        except PlaywrightError as e:
            raise ToolError(f"Could not inspect the form submit action: {e}") from e

    approval_action = None
    if is_youtube_editor:
        approval_action = "youtube_content_change"
    elif is_financial_page or submit_action == "financial_transaction":
        approval_action = "financial_transaction"
    elif is_account_settings:
        approval_action = "account_settings_change"

    if approval_action:
        summary = str(args.get("approval_summary") or "").strip()
        if not summary:
            action_description = (
                "the exact YouTube content change"
                if approval_action == "youtube_content_change"
                else "the exact purchase or payment, including its amount"
                if approval_action == "financial_transaction"
                else "the exact account-setting change"
            )
            raise ToolError(
                f"Before this action, provide approval_summary describing {action_description} "
                "for the in-app confirmation dialog."
            )
        identity = {
            "url": page.url,
            "fields": fields,
            "submit": str(submit or ""),
            "summary": summary,
        }
        challenge = _request_or_consume_browser_approval(
            action=approval_action,
            identity=identity,
            summary=summary,
            details={
                "site": "YouTube Studio" if is_youtube_editor else urlsplit(page.url).hostname or "website",
                "page": (await page.title())[:200],
                "change": summary[:2000],
                "fields": {str(key): str(value)[:500] for key, value in fields.items()},
            },
            token=args.get("execute_token"),
        )
        if challenge:
            return challenge
    filled = 0
    try:
        for sel, val in fields.items():
            await page.fill(str(sel), str(val), timeout=5000)
            filled += 1
        if submit:
            if is_youtube_editor:
                return {
                    "result": (
                        f"Filled {filled} YouTube Studio field(s); did not submit the form. "
                        "Request a separate desktopBrowserClick with an exact approval_summary "
                        "for the submit action."
                    )
                }
            if _is_whatsapp_url(page.url):
                recipient_and_message = await _whatsapp_context(page)
                target = await _element_details(submit_locator)
                target_label = " ".join(value for value in target.values() if value)
                summary = (
                    f"Send this WhatsApp message to {recipient_and_message['recipient']}: "
                    f"{recipient_and_message['message']}"
                )
                challenge = _request_or_consume_browser_approval(
                    action="whatsapp_send",
                    identity={
                        "url": page.url,
                        "fields": fields,
                        "submit": str(submit),
                        "target": target,
                        **recipient_and_message,
                    },
                    summary=summary,
                    details={
                        "site": "WhatsApp",
                        **recipient_and_message,
                        "control": target_label[:300],
                        "page": (await page.title())[:200],
                    },
                    token=args.get("execute_token"),
                )
                if challenge:
                    return challenge
            await page.click(str(submit), timeout=5000)
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"Form fill failed after {filled} field(s): {e}")
    extra = " and submitted." if submit else "."
    return {"result": f"Filled {filled} field(s){extra}"}


@register("desktopBrowserGoBack")
async def browser_go_back(args: Dict[str, Any]) -> Dict[str, Any]:
    page = await _page()
    _require_allowed_page(page)
    try:
        await page.go_back(timeout=15000)
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"Back failed: {e}")
    return {"result": f"Went back. Now on {page.url}."}


@register("desktopBrowserGoForward")
async def browser_go_forward(args: Dict[str, Any]) -> Dict[str, Any]:
    page = await _page()
    _require_allowed_page(page)
    try:
        await page.go_forward(timeout=15000)
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"Forward failed: {e}")
    return {"result": f"Went forward. Now on {page.url}."}


@register("desktopBrowserScroll")
async def browser_scroll(args: Dict[str, Any]) -> Dict[str, Any]:
    direction = (args.get("direction") or "down").lower()
    amount = int(args.get("amount", 500))
    delta = amount if direction != "up" else -amount
    page = await _page()
    _require_allowed_page(page)
    try:
        await page.mouse.wheel(0, delta)
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"Scroll failed: {e}")
    return {"result": f"Scrolled {direction} {amount}px."}


@register("desktopBrowserReadText")
async def browser_read_text(args: Dict[str, Any]) -> Dict[str, Any]:
    """Read the visible text content of the current page (trimmed)."""
    max_chars = int(args.get("max_chars", 4000))
    page = await _page()
    _require_allowed_page(page)
    try:
        text = await page.evaluate("() => document.body.innerText")
        if not text:
            text = await page.evaluate("() => document.body.textContent || ''")
        text = (text or "").strip()
        if len(text) > max_chars:
            text = text[:max_chars] + "... [truncated]"
        return {"result": f"Page text ({len(text)} chars):", "text": text}
    except Exception as e:
        raise ToolError(f"Read text failed: {e}")


@register("desktopBrowserGetLinks")
async def browser_get_links(args: Dict[str, Any]) -> Dict[str, Any]:
    """Extract all visible hyperlinks from the current page."""
    page = await _page()
    _require_allowed_page(page)
    try:
        links = await page.evaluate("""() => {
            const anchors = document.querySelectorAll('a[href]');
            const results = [];
            for (const a of anchors) {
                const text = (a.textContent || '').trim().substring(0, 100);
                const href = a.href;
                if (text && href && !href.startsWith('javascript:')) {
                    results.push({ text, href });
                }
            }
            return results;
        }""")
        if not links:
            return {"result": "No links found on the current page.", "links": []}
        summary = f"Found {len(links)} links on the page."
        formatted = "\n".join(f"  {l['text']} -> {l['href']}" for l in links[:30])
        if len(links) > 30:
            formatted += f"\n  ... and {len(links) - 30} more"
        return {"result": summary, "links": links, "text": formatted}
    except Exception as e:
        raise ToolError(f"Get links failed: {e}")


# Wrap the async handlers so FastAPI's sync threadpool path can call them.
# Each @register'd async function above is replaced by a sync wrapper below.
def _sync_wrap(async_fn):
    def wrapper(args: Dict[str, Any]) -> Dict[str, Any]:
        return _run(async_fn(args))

    wrapper.__name__ = async_fn.__name__
    wrapper.__doc__ = async_fn.__doc__
    return wrapper


def shutdown_browser() -> None:
    """Cleanly stop the Playwright browser (called on app shutdown).

    The ELYSIA browser process is isolated from the user's regular profile.
    """
    if STATE.context is None and STATE.playwright is None:
        return

    async def _stop():
        try:
            if STATE.context:
                await STATE.context.close()
        except Exception as e:
            log.debug("Failed to close browser context: %s", e)
        try:
            if STATE.playwright:
                await STATE.playwright.stop()
        except Exception as e:
            log.debug("Failed to stop Playwright: %s", e)
        STATE.reset_playwright()

    try:
        _run(_stop())
    except Exception:
        STATE.reset_playwright()


@register("desktopBrowserSetMode")
async def browser_set_mode(args: Dict[str, Any]) -> Dict[str, Any]:
    mode = (args.get("mode") or "managed").strip().lower()
    if mode != "managed":
        raise ToolError("Only managed mode with the isolated ELYSIA Chrome profile is enabled.")
    os.environ["ELYSIA_BROWSER_MODE"] = mode

    if STATE.context:
        try:
            await STATE.context.close()
        except PlaywrightError as e:
            log.warning("Could not close the managed browser context: %s", e)
    if STATE.playwright:
        try:
            await STATE.playwright.stop()
        except PlaywrightError as e:
            log.warning("Could not stop Playwright: %s", e)
    STATE.reset_playwright()

    return {"result": f"Browser mode changed to '{mode}'. Next browser action will launch with this configuration."}


@register("browserMediaControl")
async def browser_media_control(args: Dict[str, Any]) -> Dict[str, Any]:
    """Control media playback on YouTube or Spotify in the managed browser."""
    action = (args.get("action") or "").strip().lower()
    value = args.get("value")
    service = (args.get("service") or "").strip().lower()

    if service == "spotify":
        page = await _find_open_service_page(("spotify.com",)) or await _ensure_browser_async()
    elif service == "youtube":
        page = await _find_open_service_page(("youtube.com",)) or await _ensure_browser_async()
    else:
        page = await _ensure_browser_async()
        if not _url_matches_hosts(page.url, ("youtube.com", "spotify.com")):
            media_tab = await _find_open_service_page(("youtube.com", "spotify.com"))
            if media_tab is not None:
                page = media_tab

    _require_allowed_page(page)
    if _url_matches_hosts(page.url, ("spotify.com",)):
        spotify_map = {
            "play": "play",
            "resume": "resume",
            "pause": "pause",
            "stop": "stop",
            "play_pause": "play_pause",
            "next": "next",
            "previous": "previous",
        }
        if action == "volume":
            if value is None:
                raise ToolError("'value' (0-100) is required for volume action.")
            return await _spotify_browser_action_impl("volume", {"percent": value})
        if action in {"volume_up", "volume_down"}:
            return await _spotify_browser_action_impl(action, {"step": value if value is not None else 15})
        if action in spotify_map:
            return await _spotify_browser_action_impl(spotify_map[action], args)
        raise ToolError(
            f"Unsupported Spotify media action '{action}'. Valid: play, resume, pause, stop, next, previous, volume, volume_up, volume_down."
        )

    if not _url_matches_hosts(page.url, ("youtube.com",)):
        raise ToolError("No YouTube or Spotify playback tab is open in ELYSIA's managed browser.")

    if action in {"play", "resume", "pause", "stop"}:
        video = page.locator("video.html5-main-video").first
        try:
            await video.wait_for(state="attached", timeout=5000)
            is_paused = await video.evaluate("(el) => Boolean(el.paused)")
        except PlaywrightError:
            is_paused = None

        if action in {"play", "resume"}:
            if is_paused is False:
                return {"result": "YouTube video is already playing."}
            await page.keyboard.press("k")
            return {"result": "Resumed YouTube playback."}
        if action == "pause":
            if is_paused is True:
                return {"result": "YouTube video is already paused."}
            await page.keyboard.press("k")
            return {"result": "Paused YouTube playback."}
        # stop
        if is_paused is False:
            await page.keyboard.press("k")
        try:
            await video.evaluate("(el) => { el.pause(); el.currentTime = 0; }")
        except PlaywrightError:
            pass
        return {"result": "Stopped YouTube playback."}

    if action == "next":
        next_btn = page.locator("a.ytp-next-button").first
        try:
            await next_btn.wait_for(state="visible", timeout=3000)
            await next_btn.click(timeout=5000)
        except PlaywrightError:
            await page.keyboard.press("Shift+N")
        return {"result": "Switched to the next YouTube video."}

    if action == "previous":
        prev_btn = page.locator("a.ytp-prev-button").first
        try:
            await prev_btn.wait_for(state="visible", timeout=2500)
            await prev_btn.click(timeout=5000)
            return {"result": "Went back to the previous YouTube video."}
        except PlaywrightError:
            await page.go_back(timeout=15000)
            return {"result": f"Went back to the previous YouTube video ({page.url})."}

    if action in {"volume", "volume_up", "volume_down"}:
        video = page.locator("video.html5-main-video").first
        try:
            await video.wait_for(state="attached", timeout=5000)
        except PlaywrightError as e:
            raise ToolError("No YouTube video player found to adjust volume.") from e

        current_state = await page.evaluate("""() => {
            const player = document.getElementById('movie_player');
            const vid = document.querySelector('video.html5-main-video');
            let vol = 100;
            if (player && typeof player.getVolume === 'function') {
                vol = Number(player.getVolume());
            } else if (vid) {
                vol = Math.round(Number(vid.volume) * 100);
            }
            const muted = player && typeof player.isMuted === 'function'
                ? Boolean(player.isMuted())
                : Boolean(vid && vid.muted);
            return { volume: Number.isFinite(vol) ? vol : 100, muted };
        }""")
        current_vol = 0 if current_state.get("muted") else int(current_state.get("volume", 100))

        if action == "volume":
            if value is None:
                raise ToolError("'value' (0-100) is required for volume action.")
            target = max(0, min(100, int(value)))
        elif action == "volume_up":
            step = max(1, min(100, int(value))) if value is not None else 15
            target = min(100, current_vol + step)
        else:
            step = max(1, min(100, int(value))) if value is not None else 15
            target = max(0, current_vol - step)

        applied = await page.evaluate("""(target) => {
            const player = document.getElementById('movie_player');
            const vid = document.querySelector('video.html5-main-video');
            if (player && typeof player.setVolume === 'function') {
                if (target === 0 && typeof player.mute === 'function') {
                    player.mute();
                } else {
                    if (typeof player.unMute === 'function') player.unMute();
                    player.setVolume(target);
                }
            }
            if (vid) {
                vid.muted = target === 0;
                vid.volume = target / 100;
            }
            const finalVol = player && typeof player.getVolume === 'function'
                ? Math.round(Number(player.getVolume()))
                : (vid ? Math.round(Number(vid.volume) * 100) : target);
            return { volume: finalVol, muted: target === 0 };
        }""", target)
        final_vol = applied.get("volume", target)
        return {"result": f"YouTube volume set to {final_vol}%.", "volume": final_vol}

    if action in {"mute", "unmute"}:
        want_muted = action == "mute"
        await page.evaluate("""(mute) => {
            const player = document.getElementById('movie_player');
            const vid = document.querySelector('video.html5-main-video');
            if (player) {
                if (mute && typeof player.mute === 'function') player.mute();
                if (!mute && typeof player.unMute === 'function') player.unMute();
            }
            if (vid) vid.muted = mute;
        }""", want_muted)
        return {"result": "Muted YouTube." if want_muted else "Unmuted YouTube."}

    if action in {"zoom_in", "zoom_out", "zoom_reset", "zoom"}:
        video = page.locator("video.html5-main-video").first
        try:
            await video.wait_for(state="attached", timeout=5000)
        except PlaywrightError as e:
            raise ToolError("No YouTube video player found to zoom.") from e

        zoom_result = await page.evaluate("""({ action, value }) => {
            const vid = document.querySelector('video.html5-main-video');
            if (!vid) return null;
            const current = Number(vid.dataset.elysiaZoom || (vid.style.scale ? parseFloat(vid.style.scale) : 1)) || 1.0;
            let next = current;
            if (action === 'zoom_reset') {
                next = 1.0;
            } else if (action === 'zoom_in') {
                const step = value !== null && value !== undefined ? Math.max(0.05, Number(value) / 100) : 0.25;
                next = Math.min(3.0, current + step);
            } else if (action === 'zoom_out') {
                const step = value !== null && value !== undefined ? Math.max(0.05, Number(value) / 100) : 0.25;
                next = Math.max(0.5, current - step);
            } else if (action === 'zoom') {
                if (value === null || value === undefined) return { error: 'value_required' };
                const raw = Number(value);
                next = raw > 5 ? raw / 100 : raw;
                next = Math.max(0.5, Math.min(3.0, next));
            }
            next = Math.round(next * 100) / 100;
            vid.dataset.elysiaZoom = String(next);
            vid.style.transformOrigin = 'center center';
            vid.style.scale = next === 1 ? '' : String(next);
            const container = vid.closest('.html5-video-container') || vid.closest('#movie_player');
            if (container) container.style.overflow = 'hidden';
            return { scale: next, percent: Math.round(next * 100) };
        }""", {"action": action, "value": value})

        if isinstance(zoom_result, dict) and zoom_result.get("error") == "value_required":
            raise ToolError("'value' (percentage e.g. 150) is required for zoom action.")
        pct = zoom_result.get("percent", 100) if isinstance(zoom_result, dict) else 100
        return {"result": f"YouTube video zoom set to {pct}%.", "zoom_percent": pct}

    if action in {"fullscreen", "exit_fullscreen"}:
        want_fs = action == "fullscreen"
        is_fs = await page.evaluate("() => Boolean(document.fullscreenElement)")
        if is_fs == want_fs:
            return {"result": "YouTube is already in fullscreen." if want_fs else "YouTube is already in normal view."}
        fs_btn = page.locator("button.ytp-fullscreen-button").first
        try:
            await fs_btn.wait_for(state="visible", timeout=3000)
            await fs_btn.click(timeout=3000)
        except PlaywrightError:
            await page.keyboard.press("f")
        return {"result": "Entered YouTube fullscreen." if want_fs else "Exited YouTube fullscreen."}

    if action in {"theater", "default_view"}:
        want_theater = action == "theater"
        is_theater = await page.evaluate("() => Boolean(document.querySelector('ytd-watch-flexy[theater]'))")
        if is_theater == want_theater:
            return {"result": "YouTube is already in theater mode." if want_theater else "YouTube is already in default view."}
        size_btn = page.locator("button.ytp-size-button").first
        try:
            await size_btn.wait_for(state="visible", timeout=3000)
            await size_btn.click(timeout=3000)
        except PlaywrightError:
            await page.keyboard.press("t")
        return {"result": "Switched YouTube to theater mode." if want_theater else "Switched YouTube to default view."}

    shortcuts = {
        "skip": "l",
        "rewind": "j",
    }

    if action in shortcuts:
        await page.keyboard.press(shortcuts[action])
        label = {"skip": "Skipped forward 10s", "rewind": "Rewound 10s"}.get(action, action)
        return {"result": f"{label} via keyboard shortcut."}
    else:
        raise ToolError(
            f"Unknown action '{action}'. Valid: play, resume, pause, stop, next, previous, volume, volume_up, volume_down, zoom_in, zoom_out, zoom_reset, zoom, theater, default_view, fullscreen, exit_fullscreen, mute, unmute, skip, rewind."
        )


__all__ = [
    "browser_open",
    "browser_navigate",
    "browser_open_tab",
    "browser_close_tab",
    "browser_tab_action",
    "browser_search",
    "browser_open_youtube_video",
    "browser_click",
    "browser_type",
    "browser_fill_form",
    "browser_go_back",
    "browser_go_forward",
    "browser_scroll",
    "browser_read_text",
    "browser_get_links",
    "shutdown_browser",
    "browser_set_mode",
    "browser_media_control",
]


# Re-register the async handlers as synchronous wrappers so the registry
# dispatcher (which is sync) can call them uniformly.
# This MUST run after all @register decorators have executed.
from ..registry import TOOLS  # noqa: E402

for _name in [
    "desktopBrowserOpen",
    "desktopBrowserNavigate",
    "desktopBrowserOpenTab",
    "desktopBrowserCloseTab",
    "desktopBrowserSearch",
    "desktopBrowserOpenYoutubeVideo",
    "desktopBrowserClick",
    "desktopBrowserType",
    "desktopBrowserFillForm",
    "desktopBrowserGoBack",
    "desktopBrowserGoForward",
    "desktopBrowserScroll",
    "desktopBrowserReadText",
    "desktopBrowserGetLinks",
    "browserTabAction",
    "desktopBrowserSetMode",
    "browserMediaControl",
]:
    _orig = TOOLS[_name]
    if asyncio.iscoroutinefunction(_orig):
        TOOLS[_name] = _sync_wrap(_orig)
