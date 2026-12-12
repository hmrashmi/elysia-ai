import unittest
from unittest.mock import patch

from agent.backends.windows import WindowsApplicationLauncher
from agent.registry import ToolError
from agent.tools.applications import APP_COMMANDS, open_application


class SpotifyApplicationTests(unittest.TestCase):
    def test_open_application_launches_spotify_through_windows_uri_handler(self):
        with patch("agent.tools.applications.get_backend") as get_backend:
            get_backend.return_value.launcher = WindowsApplicationLauncher()
            with patch("agent.backends.windows.os.startfile", create=True) as startfile:
                result = open_application({"name": "spotify"})

        self.assertEqual(result, {"result": "Spotify opened."})
        startfile.assert_called_once_with("spotify:")

    def test_spotify_keeps_existing_linux_launch_configuration(self):
        self.assertEqual(APP_COMMANDS["spotify"]["linux_cmd"], "flatpak run com.spotify.Client")
        self.assertEqual(APP_COMMANDS["spotify"]["linux_image"], "spotify")


class WindowsApplicationLauncherTests(unittest.TestCase):
    def test_missing_executable_reports_not_found_instead_of_winerror_2(self):
        with (
            patch("agent.backends.windows.shutil.which", return_value=None),
            patch("agent.backends.windows.os.path.isfile", return_value=False),
            patch("agent.backends.windows._lookup_registered_app_path", return_value=None),
            patch("agent.backends.windows.subprocess.Popen") as popen,
        ):
            with self.assertRaisesRegex(FileNotFoundError, "was not found"):
                WindowsApplicationLauncher().launch({"exe": "missing-app.exe"})

        popen.assert_not_called()

    def test_resolved_executable_is_used_for_process_launch(self):
        resolved = r"C:\Program Files\Test App\test-app.exe"
        with (
            patch("agent.backends.windows.shutil.which", return_value=resolved),
            patch.dict("os.environ", {"COMSPEC": r"C:\Windows\System32\cmd.exe"}),
            patch("agent.backends.windows.subprocess.Popen") as popen,
        ):
            WindowsApplicationLauncher().launch({"exe": "test-app.exe"})

        self.assertEqual(popen.call_args.args[0], [resolved])

    def test_command_script_is_started_through_windows_command_processor(self):
        resolved = r"C:\Users\Test\AppData\Local\Programs\Microsoft VS Code\bin\code.cmd"
        with (
            patch("agent.backends.windows.shutil.which", return_value=resolved),
            patch("agent.backends.windows.subprocess.Popen") as popen,
        ):
            WindowsApplicationLauncher().launch({"exe": "code.cmd"})

        self.assertEqual(
            popen.call_args.args[0],
            [r"C:\Windows\System32\cmd.exe", "/c", resolved],
        )

    def test_open_application_returns_actionable_missing_app_error(self):
        with patch("agent.tools.applications.get_backend") as get_backend:
            get_backend.return_value.launcher.launch.side_effect = FileNotFoundError(
                "Application executable 'notepad.exe' was not found."
            )
            with self.assertRaisesRegex(ToolError, "Could not open Notepad"):
                open_application({"name": "notepad"})


if __name__ == "__main__":
    unittest.main()
