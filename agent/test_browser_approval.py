import asyncio
import unittest
from unittest.mock import patch

from agent.browser_approval import (
    consume_browser_approval,
    create_browser_approval,
    resolve_browser_approval,
)
from agent.registry import ToolError
from agent.server import BrowserApprovalResolution, browser_approval_resolution
from agent.tools.browser import (
    _classify_browser_click,
    _ensure_browser_managed_async,
    _is_youtube_editor_url,
    browser_click,
    browser_fill_form,
    browser_open_youtube_video,
    browser_type,
)
from starlette.requests import Request


class _FakeLocator:
    def __init__(self, click_counter=None, text="Send"):
        self.click_counter = click_counter if click_counter is not None else []
        self.text = text
        self.first = self
        self.last = self

    async def wait_for(self, **_kwargs):
        return None

    async def evaluate(self, _script):
        return {
            "text": self.text,
            "aria_label": self.text,
            "title": "",
            "test_id": "compose-btn-send",
            "role": "",
            "type": "",
            "data_icon": "send",
            "is_button": "true",
            "is_submit": "false",
            "in_footer": "true",
            "class_name": "",
        }

    async def inner_text(self, **_kwargs):
        return self.text

    async def click(self, **_kwargs):
        self.click_counter.append(True)


class _FakeWhatsAppPage:
    url = "https://web.whatsapp.com/"

    def __init__(self):
        self.click_counter = []

    def get_by_text(self, text, **_kwargs):
        return _FakeLocator(self.click_counter, text)

    def locator(self, selector):
        if "conversation-info-header-chat-title" in selector:
            return _FakeLocator(text="Vlog Contact")
        if "contenteditable" in selector:
            return _FakeLocator(text="hi")
        return _FakeLocator(self.click_counter)

    async def title(self):
        return "WhatsApp"


class _FakeYouTubeStudioPage:
    url = "https://studio.youtube.com/video/123/edit"

    def __init__(self):
        self.click_counter = []

    def get_by_text(self, text, **_kwargs):
        return _FakeLocator(self.click_counter, text)

    def locator(self, _selector):
        return _FakeLocator(self.click_counter)

    async def title(self):
        return "Video details - YouTube Studio"


class _FakeYouTubeStudioFormPage(_FakeYouTubeStudioPage):
    def __init__(self):
        super().__init__()
        self.filled = []

    def locator(self, _selector):
        return _FakeLocator(self.click_counter, text="Publish")

    async def fill(self, selector, value, **_kwargs):
        self.filled.append((selector, value))


class _FakeActionPage:
    def __init__(self, url):
        self.url = url
        self.click_counter = []
        self.filled = []

    def get_by_text(self, text, **_kwargs):
        return _FakeLocator(self.click_counter, text=text)

    def locator(self, _selector):
        return _FakeLocator(self.click_counter, text="Save")

    async def title(self):
        return "Test site"

    async def fill(self, selector, text, **_kwargs):
        self.filled.append((selector, text))


class _FakeVideoLocator:
    def __init__(self, page, is_play_button=False):
        self.page = page
        self.is_play_button = is_play_button
        self.first = self

    async def wait_for(self, **_kwargs):
        return None

    async def evaluate(self, _script):
        return self.page.is_playing

    async def click(self, **_kwargs):
        self.page.is_playing = True


class _FakeYouTubeWatchPage:
    url = "about:blank"

    def __init__(self):
        self.is_playing = False

    async def goto(self, url, **_kwargs):
        self.url = url

    def locator(self, selector):
        return _FakeVideoLocator(
            self,
            is_play_button="ytp-large-play-button" in selector,
        )

    async def title(self):
        return "Big Buck Bunny - YouTube"


class _FakeManagedContext:
    def __init__(self, pages):
        self.pages = pages
        self.created_page = None

    async def new_page(self):
        self.created_page = _FakeYouTubeStudioPage()
        return self.created_page


class _FakeManagedPage:
    def __init__(self, closed=False):
        self.closed = closed

    def is_closed(self):
        return self.closed


class BrowserApprovalTests(unittest.TestCase):
    @staticmethod
    def _request(client_host="127.0.0.1", origin=None):
        headers = [(b"host", b"127.0.0.1:8765")]
        if origin:
            headers.append((b"origin", origin.encode()))
        return Request({
            "type": "http",
            "method": "POST",
            "path": "/browser-approvals/resolve",
            "headers": headers,
            "client": (client_host, 12345),
            "server": ("127.0.0.1", 8765),
            "scheme": "http",
            "query_string": b"",
            "root_path": "",
        })

    def test_only_local_agent_resolution_can_approve(self):
        challenge = create_browser_approval(
            "whatsapp_send", "fingerprint-api", "Send message", {"message": "Hello"}
        )
        response = asyncio.run(
            browser_approval_resolution(
                BrowserApprovalResolution(token=challenge["approval_token"], approved=True),
                self._request(origin="https://attacker.example"),
            )
        )
        self.assertFalse(response["ok"])
        with self.assertRaises(ToolError):
            consume_browser_approval(
                challenge["approval_token"], "whatsapp_send", "fingerprint-api"
            )

        response = asyncio.run(
            browser_approval_resolution(
                BrowserApprovalResolution(token=challenge["approval_token"], approved=True),
                self._request(),
            )
        )
        self.assertTrue(response["ok"])
        consume_browser_approval(
            challenge["approval_token"], "whatsapp_send", "fingerprint-api"
        )

    def test_whatsapp_send_click_pauses_until_user_approval(self):
        page = _FakeWhatsAppPage()
        with patch("agent.tools.browser._page", return_value=page):
            challenge = asyncio.run(browser_click({"text": "Send"}))
            self.assertTrue(challenge["requires_confirmation"])
            self.assertEqual(challenge["details"]["recipient"], "Vlog Contact")
            self.assertEqual(challenge["details"]["message"], "hi")
            self.assertEqual(page.click_counter, [])

            resolve_browser_approval(challenge["approval_token"], True)
            result = asyncio.run(
                browser_click({"text": "Send", "execute_token": challenge["approval_token"]})
            )

        self.assertIn("Successfully clicked", result["result"])
        self.assertEqual(page.click_counter, [True])

    def test_youtube_publish_click_requires_specific_approval(self):
        page = _FakeYouTubeStudioPage()
        args = {
            "text": "Publish",
            "approval_summary": "Publish the video titled Vlog Premiere publicly.",
        }
        with patch("agent.tools.browser._page", return_value=page):
            challenge = asyncio.run(browser_click(args))
            self.assertTrue(challenge["requires_confirmation"])
            self.assertIn("Publish the video titled", challenge["summary"])
            self.assertEqual(page.click_counter, [])

            resolve_browser_approval(challenge["approval_token"], True)
            result = asyncio.run(
                browser_click({**args, "execute_token": challenge["approval_token"]})
            )

        self.assertIn("Successfully clicked", result["result"])
        self.assertEqual(page.click_counter, [True])

    def test_youtube_delete_click_requires_specific_approval(self):
        page = _FakeYouTubeStudioPage()
        args = {
            "text": "Delete",
            "approval_summary": "Delete the vlog titled Weekend in Mumbai.",
        }
        with patch("agent.tools.browser._page", return_value=page):
            challenge = asyncio.run(browser_click(args))

        self.assertTrue(challenge["requires_confirmation"])
        self.assertIn("Delete the vlog titled", challenge["summary"])
        self.assertEqual(page.click_counter, [])

    def test_youtube_form_submit_requires_a_separate_approval(self):
        page = _FakeYouTubeStudioFormPage()
        args = {
            "fields": {"#title": "Updated vlog title"},
            "submit": "Publish",
            "approval_summary": "Change the vlog title to Updated vlog title.",
        }
        with patch("agent.tools.browser._page", return_value=page):
            challenge = asyncio.run(browser_fill_form(args))
            self.assertTrue(challenge["requires_confirmation"])
            self.assertEqual(page.filled, [])
            self.assertEqual(page.click_counter, [])

            resolve_browser_approval(challenge["approval_token"], True)
            result = asyncio.run(
                browser_fill_form({**args, "execute_token": challenge["approval_token"]})
            )

        self.assertEqual(page.filled, [("#title", "Updated vlog title")])
        self.assertEqual(page.click_counter, [])
        self.assertIn("did not submit the form", result["result"])

    def test_action_requires_explicit_approval_and_is_single_use(self):
        challenge = create_browser_approval(
            "whatsapp_send",
            "fingerprint-1",
            "Send the message",
            {"recipient": "Test contact", "message": "Hello"},
        )
        token = challenge["approval_token"]

        with self.assertRaises(ToolError):
            consume_browser_approval(token, "whatsapp_send", "fingerprint-1")

        resolve_browser_approval(token, True)
        consume_browser_approval(token, "whatsapp_send", "fingerprint-1")

        with self.assertRaises(ToolError):
            consume_browser_approval(token, "whatsapp_send", "fingerprint-1")

    def test_approval_is_bound_to_the_exact_action(self):
        challenge = create_browser_approval(
            "youtube_content_change",
            "fingerprint-2",
            "Update video title",
            {"change": "Set title to New title"},
        )
        token = challenge["approval_token"]
        resolve_browser_approval(token, True)

        with self.assertRaises(ToolError):
            consume_browser_approval(token, "youtube_content_change", "different-operation")

        with self.assertRaises(ToolError):
            consume_browser_approval(token, "youtube_content_change", "fingerprint-2")

    def test_rejection_revokes_the_token(self):
        challenge = create_browser_approval(
            "whatsapp_send", "fingerprint-3", "Send", {"message": "Hello"}
        )
        token = challenge["approval_token"]
        resolve_browser_approval(token, False)

        with self.assertRaises(ToolError):
            resolve_browser_approval(token, True)

    def test_only_send_controls_and_youtube_editor_mutations_are_gated(self):
        self.assertEqual(
            _classify_browser_click("https://web.whatsapp.com/", "button Send"),
            "whatsapp_send",
        )
        self.assertIsNone(
            _classify_browser_click("https://web.whatsapp.com/", "button Select chat"),
        )
        self.assertEqual(
            _classify_browser_click("https://studio.youtube.com/video/1/edit", "Save"),
            "youtube_content_change",
        )
        self.assertIsNone(
            _classify_browser_click(
                "https://studio.youtube.com/",
                "button",
                {"is_button": "true"},
            )
        )
        self.assertIsNone(
            _classify_browser_click("https://www.youtube.com/watch?v=abc", "Save"),
        )
        self.assertTrue(_is_youtube_editor_url("https://studio.youtube.com/"))

    def test_safe_chatgpt_click_runs_without_confirmation(self):
        page = _FakeActionPage("https://chatgpt.com/")
        with (
            patch("agent.tools.browser._page", return_value=page),
            patch("agent.tools.browser.create_browser_approval") as create_approval,
        ):
            result = asyncio.run(browser_click({"text": "New chat"}))

        self.assertIn("Successfully clicked", result["result"])
        self.assertEqual(page.click_counter, [True])
        create_approval.assert_not_called()

    def test_account_setting_and_purchase_clicks_require_confirmation(self):
        cases = (
            (
                "https://chatgpt.com/settings",
                "Save changes",
                "Change my account setting to disable notifications.",
                "account_settings_change",
            ),
            (
                "https://chatgpt.com/checkout",
                "Buy",
                "Purchase the displayed plan for $10 per month.",
                "financial_transaction",
            ),
        )
        for url, text, summary, action in cases:
            with self.subTest(action=action):
                page = _FakeActionPage(url)
                with patch("agent.tools.browser._page", return_value=page):
                    challenge = asyncio.run(
                        browser_click({"text": text, "approval_summary": summary})
                    )

                self.assertTrue(challenge["requires_confirmation"])
                self.assertEqual(challenge["action"], action)
                self.assertEqual(page.click_counter, [])

    def test_account_setting_text_requires_confirmation_before_edit(self):
        page = _FakeActionPage("https://chatgpt.com/settings")
        args = {
            "selector": "#notifications",
            "text": "off",
            "approval_summary": "Disable account notification emails.",
        }
        with patch("agent.tools.browser._page", return_value=page):
            challenge = asyncio.run(browser_type(args))
            self.assertTrue(challenge["requires_confirmation"])
            self.assertEqual(page.filled, [])

            resolve_browser_approval(challenge["approval_token"], True)
            result = asyncio.run(
                browser_type({**args, "execute_token": challenge["approval_token"]})
            )

        self.assertIn("Typed", result["result"])
        self.assertEqual(page.filled, [("#notifications", "off")])

    def test_youtube_video_request_clicks_play_in_managed_session(self):
        page = _FakeYouTubeWatchPage()
        video_url = "https://www.youtube.com/watch?v=aqz-KE-bpKQ"
        with patch("agent.tools.browser._page", return_value=page):
            result = asyncio.run(
                browser_open_youtube_video(
                    {"query": video_url, "explicit_youtube_requested": True}
                )
            )

        self.assertTrue(result["playing"])
        self.assertEqual(page.url, video_url)
        self.assertTrue(page.is_playing)

    def test_closed_tab_reuses_other_page_in_managed_context(self):
        closed_page = _FakeManagedPage(closed=True)
        active_page = _FakeManagedPage()
        context = _FakeManagedContext([active_page])
        with (
            patch("agent.tools.browser.STATE.context", context),
            patch("agent.tools.browser.STATE.page", closed_page),
        ):
            result = asyncio.run(_ensure_browser_managed_async())

        self.assertIs(result, active_page)
        self.assertIs(context.created_page, None)

    def test_open_page_reuses_persistent_context_without_browser_object(self):
        active_page = _FakeManagedPage()
        context = _FakeManagedContext([active_page])
        with (
            patch("agent.tools.browser.STATE.context", context),
            patch("agent.tools.browser.STATE.page", active_page),
        ):
            result = asyncio.run(_ensure_browser_managed_async())

        self.assertIs(result, active_page)

    def test_closed_last_tab_opens_page_in_existing_managed_context(self):
        context = _FakeManagedContext([])
        with (
            patch("agent.tools.browser.STATE.context", context),
            patch("agent.tools.browser.STATE.page", _FakeManagedPage(closed=True)),
        ):
            result = asyncio.run(_ensure_browser_managed_async())

        self.assertIs(result, context.created_page)


if __name__ == "__main__":
    unittest.main()
