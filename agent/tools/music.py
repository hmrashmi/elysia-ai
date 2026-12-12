from __future__ import annotations

import logging
import subprocess
import sys
from typing import Any, Dict

from ..registry import ToolError, register

log = logging.getLogger("elysia.tools.music")


def _check_playerctl() -> None:
    if subprocess.run(["which", "playerctl"], capture_output=True).returncode != 0:
        raise ToolError("playerctl is not installed. Run: sudo pacman -S playerctl")


def _run_playerctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["playerctl", "--player=spotify", *args],
        capture_output=True,
        text=True,
    )


def _get_status() -> str:
    """Returns 'Playing', 'Paused', 'Stopped', or '' on error."""
    r = _run_playerctl("status")
    if r.returncode != 0:
        return ""
    return r.stdout.strip()


async def _spotify_web_action(action: str, args: Dict[str, Any]) -> Dict[str, Any]:
    from .browser import spotify_browser_action

    return await spotify_browser_action(action, args)


@register("musicPlayPause")
async def music_play_pause(args: Dict[str, Any]) -> Dict[str, Any]:
    action = str(args.get("action") or "play_pause").strip().lower()
    if action not in {"play_pause", "toggle", "play", "resume", "pause", "stop"}:
        action = "play_pause"
    if action == "toggle":
        action = "play_pause"
    if sys.platform == "win32":
        return await _spotify_web_action(action, args)
    _check_playerctl()
    status = _get_status()
    if not status:
        raise ToolError("Spotify is not running. Use openApplication to launch it first.")
    if status == "Stopped":
        raise ToolError(
            "Spotify is open but no song is queued. Use musicSearch to find a song first."
        )
    if action in {"pause", "stop"} and status != "Playing":
        return {"result": "Music is already paused."}
    if action in {"play", "resume"} and status == "Playing":
        return {"result": "Music is already playing."}
    cmd = "stop" if action == "stop" else "play-pause"
    r = _run_playerctl(cmd)
    if r.returncode != 0:
        raise ToolError(r.stderr.strip() or "Failed to control playback.")
    new_status = "stopped" if action == "stop" else ("paused" if status == "Playing" else "playing")
    return {"result": f"Music {new_status}."}


@register("musicNext")
async def music_next(args: Dict[str, Any]) -> Dict[str, Any]:
    if sys.platform == "win32":
        return await _spotify_web_action("next", args)
    _check_playerctl()
    status = _get_status()
    if not status:
        raise ToolError("Spotify is not running. Use openApplication to launch it first.")
    if status == "Stopped":
        raise ToolError("No song is playing. Use musicSearch to find a song first.")
    r = _run_playerctl("next")
    if r.returncode != 0:
        raise ToolError(r.stderr.strip() or "Failed to skip track.")
    return {"result": "Skipped to next track."}


@register("musicPrevious")
async def music_previous(args: Dict[str, Any]) -> Dict[str, Any]:
    if sys.platform == "win32":
        return await _spotify_web_action("previous", args)
    _check_playerctl()
    status = _get_status()
    if not status:
        raise ToolError("Spotify is not running. Use openApplication to launch it first.")
    if status == "Stopped":
        raise ToolError("No song is playing. Use musicSearch to find a song first.")
    r = _run_playerctl("previous")
    if r.returncode != 0:
        raise ToolError(r.stderr.strip() or "Failed to go back.")
    return {"result": "Went back to previous track."}


@register("musicGetCurrent")
async def music_get_current(args: Dict[str, Any]) -> Dict[str, Any]:
    if sys.platform == "win32":
        return await _spotify_web_action("current", args)
    _check_playerctl()
    status = _get_status()
    if not status:
        return {"result": "Spotify is not running."}
    if status == "Stopped":
        return {"result": "Spotify is open but nothing is playing right now."}

    meta_r = _run_playerctl("metadata", "--format", "{{artist}}||{{title}}||{{album}}")
    if meta_r.returncode != 0 or not meta_r.stdout.strip():
        return {"result": "Could not read track info from Spotify."}

    parts = meta_r.stdout.strip().split("||", 2)
    artist = parts[0].strip() if len(parts) > 0 else ""
    title  = parts[1].strip() if len(parts) > 1 else ""
    album  = parts[2].strip() if len(parts) > 2 else ""

    if not title and not artist:
        return {"result": "Nothing is playing right now."}

    summary = f"Now playing: {title} by {artist}"
    if album:
        summary += f" ({album})"
    summary += f" — {status}"

    return {"result": summary, "title": title, "artist": artist, "album": album, "status": status}


@register("musicSetVolume")
async def music_set_volume(args: Dict[str, Any]) -> Dict[str, Any]:
    direction = str(args.get("action") or args.get("direction") or "").strip().lower()
    if sys.platform == "win32":
        if direction in {"up", "volume_up", "increase", "louder", "more"}:
            return await _spotify_web_action("volume_up", {"step": args.get("step") or args.get("percent") or 15})
        if direction in {"down", "volume_down", "decrease", "quieter", "less", "lower"}:
            return await _spotify_web_action("volume_down", {"step": args.get("step") or args.get("percent") or 15})
        return await _spotify_web_action("volume", args)
    _check_playerctl()
    if not _get_status():
        raise ToolError("Spotify is not running. Use openApplication to launch it first.")
    if direction in {"up", "volume_up", "increase", "louder", "more"}:
        r = _run_playerctl("volume", "0.15+")
        if r.returncode != 0:
            raise ToolError(r.stderr.strip() or "Failed to increase volume.")
        return {"result": "Increased Spotify volume."}
    if direction in {"down", "volume_down", "decrease", "quieter", "less", "lower"}:
        r = _run_playerctl("volume", "0.15-")
        if r.returncode != 0:
            raise ToolError(r.stderr.strip() or "Failed to decrease volume.")
        return {"result": "Decreased Spotify volume."}
    if "percent" in args:
        pct = float(args["percent"])
    elif "level" in args:
        pct = float(args["level"])
    else:
        raise ToolError("Parameter 'percent' (0-100) is required.")
    pct = max(0.0, min(100.0, pct))
    r = _run_playerctl("volume", f"{pct / 100:.2f}")
    if r.returncode != 0:
        raise ToolError(r.stderr.strip() or "Failed to set volume.")
    return {"result": f"Music volume set to {int(pct)}%."}


@register("musicSearch")
async def music_search(args: Dict[str, Any]) -> Dict[str, Any]:
    query = (args.get("query") or args.get("song") or args.get("artist") or args.get("playlist") or "").strip()
    if not query:
        raise ToolError("Parameter 'query' (song, playlist, or artist name) is required.")
    log.info("musicSearch called with query: %r", query)
    if sys.platform == "win32":
        payload: Dict[str, Any] = {"query": query}
        if args.get("kind"):
            payload["kind"] = args["kind"]
        return await _spotify_web_action("search_and_play", payload)
    _check_playerctl()
    uri = f"spotify:search:{query}"
    r = subprocess.run(["xdg-open", uri], capture_output=True, text=True)
    log.info("xdg-open exit=%d stdout=%r stderr=%r", r.returncode, r.stdout.strip(), r.stderr.strip())
    if r.returncode != 0:
        raise ToolError(f"Could not open Spotify search: {r.stderr.strip()}")
    return {"result": f"Opened Spotify search for: {query}"}


__all__ = [
    "music_play_pause",
    "music_next",
    "music_previous",
    "music_get_current",
    "music_set_volume",
    "music_search",
]
