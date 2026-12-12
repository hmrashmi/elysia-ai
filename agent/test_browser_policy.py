import unittest
from unittest.mock import patch

from agent.registry import ToolError
from agent.browser_policy import reject_sensitive_adult_content, validate_browser_url
from agent.tools.iitm import iitm_open_custom
from agent.tools.search import search_youtube
from agent.tools.websites import open_personal_chrome_url, open_website


class BrowserPolicyTests(unittest.TestCase):
    def test_allows_only_requested_site_families(self):
        for url in (
            "https://chatgpt.com/",
            "https://auth.openai.com/",
            "https://web.whatsapp.com/",
            "https://open.spotify.com/",
            "https://music.youtube.com/",
            "https://youtu.be/abcdefghijk",
        ):
            with self.subTest(url=url):
                self.assertEqual(validate_browser_url(url), url)

    def test_rejects_external_hosts_and_host_suffix_spoofing(self):
        for url in (
            "https://google.com/",
            "https://chatgpt.com.evil.example/",
            "https://youtube.com.example/",
            "https://spotify.com.example/",
            "http://youtube.com/",
            "https://user:password@chatgpt.com/",
            "javascript:alert(1)",
        ):
            with self.subTest(url=url), self.assertRaises(ToolError):
                validate_browser_url(url)

    def test_about_blank_is_only_allowed_for_new_tabs(self):
        with self.assertRaises(ToolError):
            validate_browser_url("about:blank")
        self.assertEqual(validate_browser_url("about:blank", allow_blank=True), "about:blank")

    def test_custom_website_shortcut_cannot_escape_browser_allowlist(self):
        with self.assertRaises(ToolError):
            iitm_open_custom({"url": "https://example.com"})

    def test_refuses_sensitive_adult_urls_and_queries(self):
        for value in (
            "https://pornhub.com/",
            "https://www.youtube.com/results?search_query=18%2B+video",
            "search for NSFW videos",
        ):
            with self.subTest(value=value), self.assertRaisesRegex(ToolError, "content is sensitive"):
                reject_sensitive_adult_content(value)

    def test_youtube_search_refuses_adult_queries_before_launch(self):
        with patch("agent.tools.browser._run") as run_browser:
            with self.assertRaisesRegex(ToolError, "content is sensitive"):
                search_youtube({"query": "18+ videos"})

        run_browser.assert_not_called()

    def test_youtube_search_uses_the_managed_browser(self):
        with patch("agent.tools.search.open_managed_url", side_effect=lambda url: url) as open_managed:
            result = search_youtube({"query": "lofi music"})

        self.assertIn("ELYSIA's managed browser", result["result"])
        self.assertEqual(open_managed.call_args.args[0], "https://www.youtube.com/results?search_query=lofi%20music")

    def test_youtube_shortcuts_open_in_personal_chrome(self):
        with (
            patch("agent.tools.websites.open_personal_chrome_url", side_effect=lambda url: url) as open_personal,
            patch("agent.tools.websites.open_managed_url", side_effect=lambda url: url) as open_managed,
        ):
            youtube = open_website({"name": "youtube"})
            studio = open_website({"name": "YouTube Studio"})
            whatsapp = open_website({"name": "whatsapp"})

        self.assertEqual(youtube["result"], "Opened https://www.youtube.com in personal Chrome.")
        self.assertEqual(studio["result"], "Opened https://studio.youtube.com in personal Chrome.")
        self.assertIn("ELYSIA's isolated Chrome profile", whatsapp["result"])
        self.assertEqual(
            [call.args[0] for call in open_personal.call_args_list],
            ["https://www.youtube.com", "https://studio.youtube.com"],
        )
        self.assertEqual(open_managed.call_count, 1)

    def test_personal_chrome_launcher_accepts_only_youtube_urls(self):
        with (
            patch("agent.tools.websites._personal_chrome_executable", return_value="chrome.exe"),
            patch("agent.tools.websites.subprocess.Popen") as popen,
        ):
            result = open_personal_chrome_url("https://www.youtube.com")

        self.assertEqual(result, "https://www.youtube.com")
        popen.assert_called_once_with(
            ["chrome.exe", "--new-tab", "https://www.youtube.com"],
            close_fds=True,
        )
        with self.assertRaisesRegex(ToolError, "Only YouTube URLs"):
            open_personal_chrome_url("https://chatgpt.com")


if __name__ == "__main__":
    unittest.main()
