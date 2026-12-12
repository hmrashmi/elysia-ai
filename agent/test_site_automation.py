import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from agent.registry import ToolError
from agent.tools.browser import (
    browser_ask_chatgpt,
    browser_media_control,
    browser_open_youtube_video,
    browser_whatsapp_message,
    spotify_browser_action,
)
from agent.tools.coding import create_project_folder
from agent.tools.files import create_folder, open_file, open_folder
from agent.tools.music import music_play_pause, music_search, music_set_volume


class _ChatGPTLocator:
    def __init__(self, page, selector="", role_text=""):
        self.page = page
        self.selector = selector
        self.role_text = role_text
        self.first = self
        self.last = self

    async def wait_for(self, **_kwargs):
        if self.selector == "#prompt-textarea" or "send-button" in self.selector:
            return
        raise TimeoutError("not visible")

    async def inner_text(self, **_kwargs):
        if self.selector == "body":
            return self.page.body_text
        if self.selector == '[data-message-author-role="assistant"]':
            return self.page.response
        return ""

    async def is_visible(self):
        if self.role_text:
            return self.page.signed_out
        if "stop-button" in self.selector:
            return False
        return True

    async def fill(self, value, **_kwargs):
        self.page.prompt = value

    async def click(self, **_kwargs):
        self.page.submitted = True

    async def count(self):
        if self.selector == '[data-message-author-role="assistant"]':
            return 1 if self.page.submitted else 0
        return 0


class _ChatGPTPage:
    def __init__(self, signed_out=False):
        self.url = "https://chatgpt.com/"
        self.signed_out = signed_out
        self.body_text = "Log in or sign up" if signed_out else "ChatGPT"
        self.prompt = ""
        self.submitted = False
        self.response = "Here is the requested answer."

    def locator(self, selector):
        return _ChatGPTLocator(self, selector)

    def get_by_role(self, _role, name=None):
        return _ChatGPTLocator(self, role_text=str(name or ""))

    def get_by_text(self, _text, **_kwargs):
        return _ChatGPTLocator(self, role_text="Log in")


class _SpotifyLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector
        self.first = self

    def locator(self, selector):
        return _SpotifyLocator(self.page, selector)

    async def wait_for(self, **_kwargs):
        return

    async def inner_text(self, **_kwargs):
        return "Midnight City\nM83" if "tracklist-row" in self.selector else ""

    async def click(self, **_kwargs):
        if "play-button" in self.selector:
            self.page.play_clicked = True


class _SpotifyPage:
    url = "about:blank"

    def __init__(self):
        self.play_clicked = False

    async def goto(self, url, **_kwargs):
        self.url = url

    def locator(self, selector):
        return _SpotifyLocator(self, selector)


class _WhatsAppMessageLocator:
    def __init__(self, page, selector, contact_text=""):
        self.page = page
        self.selector = selector
        self.contact_text = contact_text
        self.first = self
        self.last = self

    def locator(self, selector):
        return _WhatsAppMessageLocator(self.page, selector)

    async def wait_for(self, **_kwargs):
        return

    async def inner_text(self, **_kwargs):
        if "conversation-info-header-chat-title" in self.selector:
            return self.page.active_recipient
        if "contenteditable" in self.selector:
            return self.page.draft
        return "Send"

    async def fill(self, value, **_kwargs):
        if "placeholder" in self.selector or "Search" in self.selector:
            self.page.search_query = value
        else:
            self.page.draft = value

    async def count(self):
        return 1

    async def click(self, **_kwargs):
        if self.contact_text:
            self.page.active_recipient = self.contact_text
        elif "compose-btn-send" in self.selector or "aria-label*=" in self.selector:
            self.page.sent = True

    async def evaluate(self, _script):
        return {
            "text": "Send",
            "aria_label": "Send",
            "title": "",
            "test_id": "compose-btn-send",
            "role": "button",
            "type": "",
            "data_icon": "send",
            "is_button": "true",
            "is_submit": "false",
            "in_footer": "true",
            "class_name": "",
        }


class _WhatsAppMessagePage:
    url = "https://web.whatsapp.com/"

    def __init__(self):
        self.active_recipient = ""
        self.search_query = ""
        self.draft = ""
        self.sent = False

    def locator(self, selector):
        return _WhatsAppMessageLocator(self, selector)

    def get_by_text(self, text, **_kwargs):
        return _WhatsAppMessageLocator(self, "contact", contact_text=text)

    async def title(self):
        return "WhatsApp"


class _WhatsAppAmbiguousPage(_WhatsAppMessagePage):
    def __init__(self, titles):
        super().__init__()
        self._titles = titles

    async def evaluate(self, _script):
        return self._titles


class _YouTubeControlPage:
    url = "https://www.youtube.com/watch?v=abc123"

    def __init__(self, paused=False, volume=50):
        self.paused = paused
        self.volume = volume
        self.muted = False
        self.zoom = 100
        self.fullscreen = False
        self.theater = False
        self.pressed = []

    def locator(self, selector):
        page = self

        class _VideoLoc:
            first = None

            def __init__(self):
                self.first = self

            async def wait_for(self, **_kwargs):
                return

            async def click(self, **_kwargs):
                if "fullscreen" in selector:
                    page.fullscreen = not page.fullscreen
                elif "size" in selector:
                    page.theater = not page.theater

            async def evaluate(self, script):
                if "currentTime = 0" in script:
                    page.paused = True
                    return None
                return page.paused

        return _VideoLoc()

    async def evaluate(self, script, arg=None):
        if "setVolume" in script:
            self.volume = int(arg)
            self.muted = self.volume == 0
            return {"volume": self.volume, "muted": self.muted}
        if "getVolume" in script:
            return {"volume": self.volume, "muted": self.muted}
        if "elysiaZoom" in script:
            action = arg["action"]
            val = arg.get("value")
            if action == "zoom_reset":
                self.zoom = 100
            elif action == "zoom_in":
                self.zoom = min(300, self.zoom + (int(val) if val else 25))
            elif action == "zoom_out":
                self.zoom = max(50, self.zoom - (int(val) if val else 25))
            elif action == "zoom":
                if val is None:
                    return {"error": "value_required"}
                self.zoom = max(50, min(300, int(val)))
            return {"scale": self.zoom / 100, "percent": self.zoom}
        if "fullscreenElement" in script:
            return self.fullscreen
        if "ytd-watch-flexy[theater]" in script:
            return self.theater
        return None

    @property
    def keyboard(self):
        page = self

        class _Kb:
            async def press(self, key):
                page.pressed.append(key)
                if key == "k":
                    page.paused = not page.paused

        return _Kb()


class SiteAutomationTests(unittest.TestCase):
    def test_chatgpt_submission_returns_response_without_running_it(self):
        page = _ChatGPTPage()
        with patch("agent.tools.browser._page", return_value=page):
            result = asyncio.run(browser_ask_chatgpt({"prompt": "Write a Python hello-world script"}))

        self.assertEqual(page.prompt, "Write a Python hello-world script")
        self.assertTrue(page.submitted)
        self.assertEqual(result["result"], "Here is the requested answer.")
        self.assertTrue(result["complete"])

    def test_chatgpt_signed_out_stops_before_prompt_submission(self):
        page = _ChatGPTPage(signed_out=True)
        with patch("agent.tools.browser._page", return_value=page):
            with self.assertRaisesRegex(ToolError, "signed out"):
                asyncio.run(browser_ask_chatgpt({"prompt": "Write a Python script"}))

        self.assertFalse(page.submitted)
        self.assertEqual(page.prompt, "")

    def test_windows_spotify_search_uses_managed_web_player(self):
        with patch("agent.tools.music.sys.platform", "win32"):
            with patch(
                "agent.tools.browser.spotify_browser_action",
                new_callable=AsyncMock,
                return_value={"result": "Playing 'Song' on Spotify.", "playing": True},
            ) as web_action:
                result = asyncio.run(music_search({"query": "Song"}))

        self.assertTrue(result["playing"])
        web_action.assert_called_once_with("search_and_play", {"query": "Song"})

    def test_windows_spotify_pause_resume_stop_passes_explicit_action(self):
        with patch("agent.tools.music.sys.platform", "win32"):
            with patch(
                "agent.tools.browser.spotify_browser_action",
                new_callable=AsyncMock,
                return_value={"result": "Paused Spotify playback."},
            ) as web_action:
                result = asyncio.run(music_play_pause({"action": "pause"}))

        self.assertIn("Paused", result["result"])
        web_action.assert_called_once_with("pause", {"action": "pause"})

    def test_spotify_search_uses_normal_play_control_and_verifies_playback(self):
        page = _SpotifyPage()
        with patch("agent.tools.browser._page", return_value=page):
            result = asyncio.run(
                spotify_browser_action("search_and_play", {"query": "Midnight City"})
            )

        self.assertIn("/search/Midnight%20City", page.url)
        self.assertTrue(page.play_clicked)
        self.assertEqual(result["title"], "Midnight City")
        self.assertTrue(result["playing"])

    def test_youtube_pause_resume_stop_does_not_mis_toggle(self):
        page = _YouTubeControlPage(paused=False)
        with patch("agent.tools.browser._ensure_browser_async", return_value=page):
            res_pause = asyncio.run(browser_media_control({"action": "pause"}))
            self.assertIn("Paused", res_pause["result"])
            self.assertTrue(page.paused)

            res_pause_again = asyncio.run(browser_media_control({"action": "pause"}))
            self.assertIn("already paused", res_pause_again["result"])

            res_resume = asyncio.run(browser_media_control({"action": "resume"}))
            self.assertIn("Resumed", res_resume["result"])
            self.assertFalse(page.paused)

            res_stop = asyncio.run(browser_media_control({"action": "stop"}))
            self.assertIn("Stopped", res_stop["result"])
            self.assertTrue(page.paused)

    def test_youtube_volume_more_less_and_zoom_controls(self):
        page = _YouTubeControlPage(paused=False, volume=50)
        with patch("agent.tools.browser._ensure_browser_async", return_value=page):
            up = asyncio.run(browser_media_control({"action": "volume_up"}))
            self.assertEqual(up["volume"], 65)

            down = asyncio.run(browser_media_control({"action": "volume_down", "value": 25}))
            self.assertEqual(down["volume"], 40)

            exact = asyncio.run(browser_media_control({"action": "volume", "value": 80}))
            self.assertEqual(exact["volume"], 80)

            z_in = asyncio.run(browser_media_control({"action": "zoom_in"}))
            self.assertEqual(z_in["zoom_percent"], 125)

            z_out = asyncio.run(browser_media_control({"action": "zoom_out"}))
            self.assertEqual(z_out["zoom_percent"], 100)

            z_set = asyncio.run(browser_media_control({"action": "zoom", "value": 150}))
            self.assertEqual(z_set["zoom_percent"], 150)

            z_reset = asyncio.run(browser_media_control({"action": "zoom_reset"}))
            self.assertEqual(z_reset["zoom_percent"], 100)

            th = asyncio.run(browser_media_control({"action": "theater"}))
            self.assertIn("theater", th["result"].lower())
            self.assertTrue(page.theater)

            fs = asyncio.run(browser_media_control({"action": "fullscreen"}))
            self.assertIn("fullscreen", fs["result"].lower())
            self.assertTrue(page.fullscreen)

    def test_whatsapp_message_sends_directly_when_contact_and_message_are_clear(self):
        page = _WhatsAppMessagePage()
        args = {"recipient": "Shankar Anna", "message": "I will call you at 6."}
        with patch("agent.tools.browser._page", return_value=page):
            result = asyncio.run(browser_whatsapp_message(args))

        self.assertTrue(page.sent)
        self.assertTrue(result["sent"])
        self.assertEqual(result["recipient"], "Shankar Anna")
        self.assertEqual(result["message"], "I will call you at 6.")
        self.assertIn("Sent WhatsApp message to Shankar Anna", result["result"])

    def test_whatsapp_ambiguous_contact_asks_followup_without_sending(self):
        page = _WhatsAppAmbiguousPage(["Rashmi Sharma", "Rashmi Rao"])
        args = {"recipient": "Rashmi", "message": "On my way"}
        with patch("agent.tools.browser._page", return_value=page):
            with self.assertRaisesRegex(ToolError, "Multiple WhatsApp contacts match 'Rashmi'"):
                asyncio.run(browser_whatsapp_message(args))

        self.assertFalse(page.sent)

    def test_create_folder_uses_configured_workspace_and_respects_explicit_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir()
            explicit_parent = Path(tmp) / "custom_loc"
            explicit_parent.mkdir()
            with (
                patch.dict(os.environ, {"ELYSIA_WORKSPACE": str(ws)}),
                patch("agent.tools.files.SAFE_ROOTS", [Path(tmp)]),
            ):
                res_ws = create_folder({"name": "Rashmi"})
                self.assertEqual(Path(res_ws["path"]).resolve(), (ws / "Rashmi").resolve())
                self.assertTrue((ws / "Rashmi").is_dir())
                self.assertIn(str((ws / "Rashmi").resolve()), res_ws["result"])

                res_loc = create_folder({"name": "Rashmi", "location": str(explicit_parent)})
                self.assertEqual(Path(res_loc["path"]).resolve(), (explicit_parent / "Rashmi").resolve())
                self.assertTrue((explicit_parent / "Rashmi").is_dir())

                res_proj = create_project_folder({"path": "MyApp"})
                self.assertEqual(Path(res_proj["path"]).resolve(), (ws / "MyApp").resolve())

    def test_open_file_and_open_folder_use_configured_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            sub = ws / "Rashmi"
            sub.mkdir(parents=True)
            sample = sub / "notes.txt"
            sample.write_text("hello", encoding="utf-8")
            with (
                patch.dict(os.environ, {"ELYSIA_WORKSPACE": str(ws)}),
                patch("agent.tools.files.SAFE_ROOTS", [Path(tmp)]),
                patch("agent.tools.files._open_with_os") as opener,
            ):
                res_file = open_file({"name": "notes.txt"})
                self.assertEqual(Path(res_file["path"]).resolve(), sample.resolve())

                res_folder = open_folder({"name": "Rashmi"})
                self.assertEqual(Path(res_folder["path"]).resolve(), sub.resolve())
                self.assertEqual(opener.call_count, 2)

    def test_open_file_matches_stem_and_partial_names_inside_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            desktop = Path(tmp) / "Desktop"
            desktop.mkdir()
            resume_pdf = desktop / "resume.pdf"
            resumee_pdf = desktop / "resumee.pdf"
            notes_dir = desktop / "student notes"
            resume_pdf.write_text("pdf", encoding="utf-8")
            resumee_pdf.write_text("pdf2", encoding="utf-8")
            notes_dir.mkdir()
            with (
                patch("agent.tools.files.FOLDER_ALIASES", {"desktop": desktop}),
                patch("agent.tools.files.SAFE_ROOTS", [Path(tmp)]),
                patch("agent.tools.files._open_with_os") as opener,
            ):
                res1 = open_file({"name": "resume", "location": "desktop"})
                self.assertEqual(Path(res1["path"]).resolve(), resume_pdf.resolve())

                res2 = open_file({"name": "notes", "location": "desktop"})
                self.assertEqual(Path(res2["path"]).resolve(), notes_dir.resolve())
                self.assertEqual(opener.call_count, 2)

    def test_windows_spotify_volume_up_and_down_routes_to_web_player(self):
        with patch("agent.tools.music.sys.platform", "win32"):
            with patch(
                "agent.tools.browser.spotify_browser_action",
                new_callable=AsyncMock,
                return_value={"result": "Spotify Web Player volume set to approximately 65%.", "volume": 65},
            ) as web_action:
                up = asyncio.run(music_set_volume({"direction": "up"}))
                down = asyncio.run(music_set_volume({"direction": "down", "step": 20}))

        self.assertEqual(up["volume"], 65)
        self.assertEqual(web_action.call_args_list[0].args, ("volume_up", {"step": 15}))
        self.assertEqual(web_action.call_args_list[1].args, ("volume_down", {"step": 20}))


if __name__ == "__main__":
    unittest.main()
