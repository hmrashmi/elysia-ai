import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .base import (
    ApplicationLauncher,
    AudioController,
    ClipboardManager,
    OSBackend,
    ScreenshotManager,
    TerminalManager,
    WindowManager,
)

class WindowsWindowManager(WindowManager):
    def get_foreground_window(self) -> Any:
        try:
            import win32gui
            hwnd = win32gui.GetForegroundWindow()
            return hwnd if hwnd else None
        except Exception:
            return None

    def get_window_title(self, hwnd: Any) -> str:
        try:
            import win32gui
            return win32gui.GetWindowText(hwnd)
        except Exception:
            return ""

    def show_window(self, hwnd: Any, cmd: int) -> None:
        try:
            import win32gui
            win32gui.ShowWindow(hwnd, cmd)
        except Exception as e:
            import logging
            logging.debug("Failed to show window: %s", e)

    def close_window(self, hwnd: Any) -> None:
        try:
            import win32con
            import win32gui
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        except Exception as e:
            import logging
            logging.debug("Failed to close window: %s", e)

    def find_window_by_title(self, query: str) -> Any:
        try:
            import win32gui
            matches = []
            def cb(h, _):
                if win32gui.IsWindowVisible(h):
                    t = win32gui.GetWindowText(h)
                    if t and query.lower() in t.lower():
                        matches.append(h)
                return True
            win32gui.EnumWindows(cb, None)
            return matches[0] if matches else None
        except Exception:
            return None

    def focus(self, hwnd: Any) -> None:
        try:
            import win32gui
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            self.show_window(hwnd, 9) # SW_RESTORE
            time.sleep(0.1)
            try:
                import win32gui
                win32gui.SetForegroundWindow(hwnd)
            except Exception as e:
                import logging
                logging.debug("Failed to set foreground window: %s", e)


class WindowsAudioController(AudioController):
    def _init_pycaw(self):
        try:
            from ctypes import cast, POINTER
            import comtypes
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
            devices = AudioUtilities.GetSpeakers()
            interface = devices.Activate(IAudioEndpointVolume._iid_, comtypes.CLSCTX_ALL, None)
            return cast(interface, POINTER(IAudioEndpointVolume))
        except Exception:
            return None

    def get_volume(self) -> float:
        iface = self._init_pycaw()
        if iface:
            try:
                return float(iface.GetMasterVolumeLevelScalar())
            except Exception as e:
                import logging
                logging.debug("Failed to get volume: %s", e)
        return 0.5

    def set_volume(self, value: float) -> None:
        iface = self._init_pycaw()
        if iface:
            try:
                iface.SetMasterVolumeLevelScalar(value, None)
            except Exception as e:
                import logging
                logging.debug("Failed to set volume: %s", e)

    def toggle_mute(self) -> bool:
        iface = self._init_pycaw()
        if iface:
            try:
                current = bool(iface.GetMute())
                iface.SetMute(1 if not current else 0, None)
                return not current
            except Exception as e:
                import logging
                logging.debug("Failed to toggle mute: %s", e)
        return False


class WindowsClipboardManager(ClipboardManager):
    def copy(self) -> None:
        try:
            import pyautogui
            pyautogui.hotkey("ctrl", "c")
        except Exception as e:
            import logging
            logging.debug("Failed to copy: %s", e)

    def paste(self) -> None:
        try:
            import pyautogui
            pyautogui.hotkey("ctrl", "v")
        except Exception as e:
            import logging
            logging.debug("Failed to paste: %s", e)

    def read(self) -> str:
        try:
            import pyperclip
            return pyperclip.paste() or ""
        except Exception:
            return ""

    def write(self, text: str) -> None:
        try:
            import pyperclip
            pyperclip.copy(text)
        except Exception as e:
            import logging
            logging.debug("Failed to write clipboard: %s", e)


class WindowsScreenshotManager(ScreenshotManager):
    def capture(self) -> Any:
        try:
            from PIL import ImageGrab
            return ImageGrab.grab(all_screens=True)
        except Exception:
            raise Exception("Screen capture failed")

    def capture_region(self, bbox: Tuple[int, int, int, int]) -> Any:
        try:
            from PIL import ImageGrab
            return ImageGrab.grab(bbox=bbox, all_screens=False)
        except Exception:
            raise Exception("Region capture failed")

    def active_window_bbox(self) -> Optional[Tuple[int, int, int, int]]:
        try:
            import win32gui
            hwnd = win32gui.GetForegroundWindow()
            if not hwnd: return None
            return win32gui.GetWindowRect(hwnd)
        except Exception:
            return None


class WindowsApplicationLauncher(ApplicationLauncher):
    def launch(self, spec: Dict[str, str]) -> None:
        if "exe" in spec:
            exe = spec["exe"]
            resolved_exe = _resolve_windows_executable(exe)
            if not resolved_exe:
                raise FileNotFoundError(
                    f"Application executable '{exe}' was not found on PATH or in Windows App Paths."
                )
            command = (
                [os.environ.get("COMSPEC", "cmd.exe"), "/c", resolved_exe]
                if resolved_exe.lower().endswith((".cmd", ".bat"))
                else [resolved_exe]
            )
            subprocess.Popen(
                command, shell=False, close_fds=True,
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        elif "shell" in spec:
            subprocess.Popen(f'start "" {spec["shell"]}', shell=True, close_fds=True)
        elif "uwp" in spec:
            subprocess.Popen(f'start "" {spec["uwp"]}', shell=True, close_fds=True)
        elif "uri" in spec:
            os.startfile(spec["uri"])

    def close(self, spec: Dict[str, str], force: bool) -> None:
        image = spec["image"]
        graceful_flag = "" if force else ""
        force_flag = " /F" if force else ""
        subprocess.run(f'taskkill /IM "{image}"{graceful_flag}{force_flag}', shell=True, capture_output=True, timeout=10)
        time.sleep(0.2)


def _lookup_registered_app_path(exe: str) -> Optional[str]:
    if os.name != "nt":
        return None

    import winreg

    key_path = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{os.path.basename(exe)}"
    access = winreg.KEY_READ
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY, 0):
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, key_path, 0, access | view) as key:
                    value, _ = winreg.QueryValueEx(key, None)
            except OSError:
                continue

            registered_path = os.path.expandvars(str(value).strip().strip('"'))
            if os.path.isfile(registered_path):
                return registered_path
    return None


def _resolve_windows_executable(exe: str) -> Optional[str]:
    resolved = shutil.which(exe)
    if resolved:
        return resolved
    if os.path.isfile(exe):
        return str(Path(exe).resolve())
    return _lookup_registered_app_path(exe)

class WindowsTerminalManager(TerminalManager):
    def run_command(self, command: str) -> str:
        res = subprocess.run(command, shell=True, capture_output=True, text=True)
        return res.stdout + res.stderr

    def install_package(self, package: str) -> str:
        return "Package installation not supported on Windows terminal manager."

class WindowsBackend(OSBackend):
    def __init__(self):
        self.window_manager = WindowsWindowManager()
        self.audio = WindowsAudioController()
        self.clipboard = WindowsClipboardManager()
        self.screenshot = WindowsScreenshotManager()
        self.launcher = WindowsApplicationLauncher()
        self.terminal = WindowsTerminalManager()
