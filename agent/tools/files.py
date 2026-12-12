"""
File management: create / read / rename / delete / move / open / search.

Safety model:
  * All paths are resolved with expanduser and normalized to absolute.
  * Deletion sends files/folders to the Recycle Bin via `send2trash` when
    available (preferred), and otherwise refuses to delete rather than
    permanently removing data.
  * Operations are confined to a set of SAFE_ROOTS by default; paths that
    escape these roots (e.g. C:\\Windows) are rejected unless explicitly
    marked `allow_anywhere` by the caller.
"""

from __future__ import annotations

import fnmatch
import json
import os
import platform
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..registry import ToolError, register

HOME = Path(os.path.expanduser("~"))
PROJECT_ROOT = Path(__file__).resolve().parents[2]

if platform.system() == "Windows":
    _ROOT = Path("C:\\")
elif platform.system() == "Darwin":
    _ROOT = Path("/System/Volumes/Data")
else:
    _ROOT = Path("/")

# Roots under which file operations are freely permitted.
SAFE_ROOTS: List[Path] = [
    HOME,
    HOME / "Desktop",
    HOME / "Documents",
    HOME / "Downloads",
    HOME / "Pictures",
    HOME / "Music",
    HOME / "Videos",
    PROJECT_ROOT,
    Path(os.getcwd()),  # project root
]

# Friendly folder aliases -> resolved path.
FOLDER_ALIASES: Dict[str, Path] = {
    "desktop": HOME / "Desktop",
    "documents": HOME / "Documents",
    "downloads": HOME / "Downloads",
    "pictures": HOME / "Pictures",
    "photos": HOME / "Pictures",
    "music": HOME / "Music",
    "videos": HOME / "Videos",
    "home": HOME,
    "this pc": _ROOT,
    "c drive": _ROOT,
}


def get_configured_workspace() -> Path:
    """Return ELYSIA's configured workspace directory."""
    env_ws = (os.environ.get("ELYSIA_WORKSPACE") or "").strip()
    if env_ws:
        return Path(os.path.expandvars(os.path.expanduser(env_ws))).resolve()

    data_dir = Path(os.path.expandvars(os.path.expanduser(os.environ.get("ELYSIA_DATA_DIR") or str(PROJECT_ROOT))))
    for settings_path in (data_dir / "settings.json", PROJECT_ROOT / "settings.json"):
        try:
            if settings_path.is_file():
                data = json.loads(settings_path.read_text(encoding="utf-8"))
                ws = (data.get("workspaceDir") or data.get("workspace") or "").strip()
                if ws:
                    return Path(os.path.expandvars(os.path.expanduser(ws))).resolve()
        except Exception:
            continue

    return PROJECT_ROOT.resolve()


def _resolve_folder(name_or_path: Optional[str]) -> Path:
    if not name_or_path:
        raise ToolError("Parameter 'name' or 'path' is required.")
    key = str(name_or_path).strip().lower()
    if key in {"workspace", "configured workspace", "elysia workspace"}:
        return get_configured_workspace()
    if key in FOLDER_ALIASES:
        return FOLDER_ALIASES[key]
    expanded = os.path.expandvars(os.path.expanduser(str(name_or_path).strip()))
    p = Path(expanded)
    if not p.is_absolute():
        parts = [part for part in re_split_parts(expanded) if part]
        if parts and parts[0].lower() in FOLDER_ALIASES:
            return FOLDER_ALIASES[parts[0].lower()].joinpath(*parts[1:]).resolve()
        return (get_configured_workspace() / p).resolve()
    return p.resolve()


def re_split_parts(raw: str) -> List[str]:
    return [p for p in raw.replace("\\", "/").split("/") if p and p != "."]


def resolve_target_path(
    target: Optional[str],
    location: Optional[str] = None,
    *,
    default_base: Optional[Path] = None,
) -> Path:
    """Resolve a file or folder path against an optional location or configured workspace."""
    if not target:
        raise ToolError("Parameter 'path' or 'name' is required.")
    expanded = os.path.expandvars(os.path.expanduser(str(target).strip()))
    candidate = Path(expanded)
    if candidate.is_absolute():
        return candidate.resolve()

    parts = re_split_parts(expanded)
    if location:
        base = _resolve_folder(location)
        return (base / candidate).resolve()

    if parts:
        first_lower = parts[0].lower()
        if first_lower in {"workspace", "configured workspace", "elysia workspace"}:
            return get_configured_workspace().joinpath(*parts[1:]).resolve()
        if first_lower in FOLDER_ALIASES:
            return FOLDER_ALIASES[first_lower].joinpath(*parts[1:]).resolve()

    base = default_base or get_configured_workspace()
    return (base / candidate).resolve()


def _resolve_file(path: Optional[str], *, must_exist: bool = False, location: Optional[str] = None) -> Path:
    if not path:
        raise ToolError("Parameter 'path' is required.")
    p = resolve_target_path(path, location=location)
    if must_exist and not p.exists():
        raise ToolError(f"File does not exist: {p}")
    return p


def _ensure_safe(p: Path, allow_anywhere: bool = False) -> None:
    if allow_anywhere:
        return
    real = str(p)
    roots = [*SAFE_ROOTS, get_configured_workspace()]
    for root in roots:
        try:
            root_real = str(root.resolve())
        except Exception:
            continue
        if real == root_real or real.startswith(root_real + os.sep):
            return
    raise ToolError(
        f"Path '{p}' is outside ELYSIA's safe folders (Desktop, Documents, "
        f"Downloads, Pictures, Music, Videos, home, and the configured workspace). "
        f"Pass allow_anywhere=true only if you really mean it."
    )


def _open_with_os(target: Path) -> None:
    if platform.system() == "Windows":
        if target.is_dir():
            subprocess.Popen(f'explorer "{target}"', shell=True, close_fds=True)
        else:
            os.startfile(str(target))  # type: ignore[attr-defined]
    elif platform.system() == "Darwin":
        subprocess.Popen(["open", str(target)], close_fds=True)
    else:
        subprocess.Popen(["xdg-open", str(target)], close_fds=True)


def _find_matching_entry(
    name: str,
    *,
    want_dir: bool,
    location: Optional[str] = None,
) -> Optional[Path]:
    """Find a unique file or folder by exact name, stem, or word/substring match."""
    skip_dirs = {".git", "node_modules", "venv", ".venv", "__pycache__", "dist", "oracleJdk-27"}
    if location:
        loc_path = _resolve_folder(location)
        search_roots = [loc_path]
        if location.strip().lower() == "desktop" and (HOME / "OneDrive" / "Desktop").exists():
            search_roots.append(HOME / "OneDrive" / "Desktop")
    else:
        search_roots = [
            get_configured_workspace(),
            HOME / "Desktop",
            HOME / "OneDrive" / "Desktop",
            HOME / "Documents",
            HOME / "Downloads",
        ]

    needle = name.strip().casefold()
    tokens = [tok for tok in needle.split() if tok]
    exact_matches: List[Path] = []
    stem_matches: List[Path] = []
    fuzzy_matches: List[Path] = []
    seen = set()

    for root in search_roots:
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs]
            entries = dirnames if want_dir else filenames
            for entry in entries:
                candidate = (Path(dirpath) / entry).resolve()
                if candidate in seen:
                    continue
                entry_cf = entry.casefold()
                stem_cf = Path(entry).stem.casefold()
                if entry_cf == needle:
                    seen.add(candidate)
                    exact_matches.append(candidate)
                elif not want_dir and stem_cf == needle:
                    seen.add(candidate)
                    stem_matches.append(candidate)
                elif needle in entry_cf or (tokens and all(tok in entry_cf for tok in tokens)):
                    seen.add(candidate)
                    fuzzy_matches.append(candidate)

    for tier in (exact_matches, stem_matches, fuzzy_matches):
        if len(tier) == 1:
            return tier[0]
        if len(tier) > 1:
            kind = "folders" if want_dir else "files"
            listed = ", ".join(m.name for m in tier[:5])
            raise ToolError(
                f"Multiple {kind} match '{name}': {listed}. Ask which one the user wants to open."
            )
    return None


@register("createFile")
def create_file(args: Dict[str, Any]) -> Dict[str, Any]:
    path = args.get("path")
    content = args.get("content", "")
    overwrite = bool(args.get("overwrite", False))
    p = _resolve_file(path)
    _ensure_safe(p)

    if p.exists() and not overwrite:
        raise ToolError(
            f"File already exists: {p}. Pass overwrite=true to replace it."
        )
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(content), encoding="utf-8")
    return {"result": f"Created file: {p}", "path": str(p)}


@register("readFile")
def read_file(args: Dict[str, Any]) -> Dict[str, Any]:
    path = args.get("path")
    max_chars = int(args.get("max_chars", 8000))
    p = _resolve_file(path, must_exist=True)
    _ensure_safe(p)
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except UnicodeDecodeError:
        return {"result": f"(Binary file, {p.stat().st_size} bytes): {p}"}
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n…[truncated, {len(text) - max_chars} more chars]"
    return {"result": text, "path": str(p)}


@register("renameFile")
def rename_file(args: Dict[str, Any]) -> Dict[str, Any]:
    path = args.get("path")
    new_name = args.get("new_name")
    if not new_name:
        raise ToolError("Parameter 'new_name' is required.")
    p = _resolve_file(path, must_exist=True)
    _ensure_safe(p)
    target = (p.parent / str(new_name)).resolve()
    _ensure_safe(target)
    if target.exists():
        raise ToolError(f"A file already exists at the target name: {target}")
    p.rename(target)
    return {"result": f"Renamed {p.name} -> {target.name}", "path": str(target)}


@register("deleteFile")
def delete_file(args: Dict[str, Any]) -> Dict[str, Any]:
    path = args.get("path")
    permanent = bool(args.get("permanent", False))
    p = _resolve_file(path, must_exist=True)
    _ensure_safe(p)

    if permanent:
        if p.is_dir():
            import shutil

            shutil.rmtree(p)
        else:
            p.unlink()
        return {"result": f"Permanently deleted: {p}"}

    # Prefer recycle bin.
    try:
        import send2trash  # type: ignore

        send2trash.send2trash(str(p))
        return {"result": f"Moved to Recycle Bin: {p}"}
    except ImportError:
        raise ToolError(
            "Safe deletion requires the 'send2trash' package. Install it or pass "
            "permanent=true (use with care)."
        )
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"Could not move to Recycle Bin: {e}")


@register("moveFile")
def move_file(args: Dict[str, Any]) -> Dict[str, Any]:
    path = args.get("path")
    destination = args.get("destination")
    p = _resolve_file(path, must_exist=True)
    _ensure_safe(p)
    dest = Path(os.path.expandvars(os.path.expanduser(str(destination)))).resolve()
    # If destination is an existing directory, keep the filename.
    if dest.is_dir():
        dest = dest / p.name
    _ensure_safe(dest)
    if dest.exists():
        raise ToolError(f"Destination already exists: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    p.rename(dest)
    return {"result": f"Moved {p.name} -> {dest}", "path": str(dest)}


@register("createFolder")
def create_folder(args: Dict[str, Any]) -> Dict[str, Any]:
    name_or_path = args.get("path") or args.get("name")
    location = args.get("location")
    if not name_or_path:
        raise ToolError("Parameter 'name' or 'path' is required.")
    folder = resolve_target_path(str(name_or_path), location=location, default_base=get_configured_workspace())
    _ensure_safe(folder)
    existed = folder.exists()
    if existed and not folder.is_dir():
        raise ToolError(f"A file already exists at {folder}.")
    folder.mkdir(parents=True, exist_ok=True)
    msg = (
        f"Folder '{folder.name}' already exists at {folder}"
        if existed
        else f"Created folder '{folder.name}' at {folder}"
    )
    return {
        "result": msg,
        "path": str(folder),
        "workspace": str(get_configured_workspace()),
        "existed": existed,
    }


@register("openFile")
def open_file(args: Dict[str, Any]) -> Dict[str, Any]:
    target = args.get("path") or args.get("name")
    location = args.get("location")
    if not target:
        raise ToolError("Parameter 'path' or 'name' is required.")
    raw_target = str(target).strip()
    p = resolve_target_path(raw_target, location=location, default_base=get_configured_workspace())
    if not p.exists():
        parts = re_split_parts(raw_target)
        search_name = Path(raw_target).name
        search_loc = str(location) if location else (parts[0] if len(parts) == 2 and parts[0].lower() in FOLDER_ALIASES else None)
        matched = _find_matching_entry(search_name, want_dir=False, location=search_loc)
        if matched is None:
            matched = _find_matching_entry(search_name, want_dir=True, location=search_loc)
        if matched is not None:
            p = matched
    if not p.exists():
        raise ToolError(f"File does not exist: {p}")
    _ensure_safe(p)
    _open_with_os(p)
    kind = "folder" if p.is_dir() else "file"
    return {"result": f"Opened {kind}: {p}", "path": str(p)}


@register("openFolder")
def open_folder(args: Dict[str, Any]) -> Dict[str, Any]:
    target = args.get("name") or args.get("path")
    location = args.get("location")
    if not target:
        raise ToolError("Parameter 'name' or 'path' is required.")
    raw_target = str(target).strip()
    if location:
        folder = resolve_target_path(raw_target, location=str(location))
    else:
        folder = _resolve_folder(raw_target)
    if not folder.exists():
        parts = re_split_parts(raw_target)
        search_name = Path(raw_target).name
        search_loc = str(location) if location else (parts[0] if len(parts) == 2 and parts[0].lower() in FOLDER_ALIASES else None)
        matched = _find_matching_entry(search_name, want_dir=True, location=search_loc)
        if matched is None:
            matched = _find_matching_entry(search_name, want_dir=False, location=search_loc)
        if matched is not None:
            folder = matched
    if not folder.exists():
        raise ToolError(f"Folder does not exist: {folder}")
    _ensure_safe(folder)
    _open_with_os(folder)
    kind = "folder" if folder.is_dir() else "file"
    return {"result": f"Opened {kind}: {folder}", "path": str(folder)}


@register("listFiles")
def list_files(args: Dict[str, Any]) -> Dict[str, Any]:
    folder = _resolve_folder(args.get("name") or args.get("path"))
    if not folder.exists():
        raise ToolError(f"Folder does not exist: {folder}")
    pattern = args.get("pattern") or "*"
    try:
        names = sorted(
            [p.name + ("/" if p.is_dir() else "") for p in folder.glob(pattern)]
        )
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"Could not list folder: {e}")
    return {
        "result": f"{len(names)} item(s) in {folder}",
        "items": names[:500],
        "count": len(names),
    }


@register("searchFiles")
def search_files(args: Dict[str, Any]) -> Dict[str, Any]:
    """Find files by name glob or extension under a folder.

    Examples:
      name="*.py" under "Documents"          -> all python files
      extension="py"                          -> same as name="*.py"
      name="report*" under "Desktop"
    """
    folder = _resolve_folder(args.get("folder") or args.get("under") or "home")
    name = args.get("name") or args.get("pattern")
    extension = args.get("extension")
    limit = int(args.get("limit", 100))

    if extension:
        if not str(extension).startswith("."):
            extension = "." + str(extension)
        pattern = "*" + str(extension)
    elif name:
        pattern = str(name)
    else:
        raise ToolError("Provide 'name' glob or 'extension'.")

    if not folder.exists():
        raise ToolError(f"Folder does not exist: {folder}")

    matches: List[str] = []
    for root, _dirs, files in os.walk(folder):
        for fname in files:
            if fnmatch.fnmatch(fname.lower(), pattern.lower()):
                matches.append(os.path.join(root, fname))
                if len(matches) >= limit:
                    break
        if len(matches) >= limit:
            break

    return {
        "result": f"Found {len(matches)} file(s) matching '{pattern}' under {folder}",
        "matches": matches,
        "count": len(matches),
    }


__all__ = [
    "get_configured_workspace",
    "resolve_target_path",
    "create_folder",
    "create_file",
    "open_file",
    "read_file",
    "rename_file",
    "delete_file",
    "move_file",
    "open_folder",
    "list_files",
    "search_files",
]
