"""Settings: environment variable > config.json > built-in default. Nothing here does any work."""
from __future__ import annotations

import json
import os

APP_DIR = os.path.dirname(os.path.abspath(__file__))
# Release number. Small change: 1.0 -> 1.1 -> 1.2. Large change: 1.x -> 2.0. Update CHANGELOG.txt with each release.
VERSION = "2.9"
VERSION_NAME = "Curveball Tools"     # shown after the number in the title bar ("" for none)


CONFIG_PATH = os.path.join(APP_DIR, "config.json")
LOG_PATH = os.path.join(APP_DIR, "audit_gui.log")
CONFIG_PROBLEMS: list[str] = []   # things wrong with config.json; the GUI shows them instead of failing silently


def _load_config(path: str = CONFIG_PATH) -> tuple[dict, str]:
    """Optional config.json next to the scripts (see config.example.json). Returns (settings, problem).
    A missing file is fine (problem is ''); a file that can't be read or parsed is reported, not ignored silently."""
    try:
        with open(path, encoding="utf-8-sig") as fh:  # utf-8-sig: Notepad / PowerShell may add a BOM
            cfg = json.load(fh)
    except FileNotFoundError:
        return {}, ""
    except json.JSONDecodeError as e:
        hint = r" (in JSON a Windows path needs doubled backslashes, C:\\Users\\you\\..., or forward slashes)" \
            if "escape" in e.msg.lower() else ""
        return {}, f"config.json is not valid JSON - {e.msg} at line {e.lineno}, column {e.colno}{hint}"
    except (OSError, ValueError) as e:
        return {}, f"config.json could not be read - {e}"
    if not isinstance(cfg, dict):
        return {}, "config.json must contain a JSON object like {\"repo_dir\": \"...\"}"
    return cfg, ""


_CFG, _problem = _load_config()
if _problem:
    CONFIG_PROBLEMS.append(_problem + " - the settings in it were ignored")


def _setting(env_name: str, key: str, default, path: bool = False, cfg: dict | None = None) -> str:
    """Environment variable > config.json > built-in default (paths get ~ and %VARS% expanded).
    Only a missing or empty value falls through to the next source, so 0 and False in config.json are respected."""
    cfg = _CFG if cfg is None else cfg
    value = os.environ.get(env_name)
    if value in (None, ""):
        value = cfg.get(key)
    if value is None or value == "":
        value = default
    return os.path.expanduser(os.path.expandvars(str(value))) if path else str(value)


REPO_URL = _setting("AUDIT_REPO_URL", "repo_url", "https://github.com/Bandwidth/ipeng-config-backup.git")
BRANCH = _setting("AUDIT_BRANCH", "branch", "backups")
NETBOX_URL = _setting("NETBOX_URL", "netbox_url", "https://netbox.bandwidth.com")   # pre-filled in the NetBox sync window
# Defaults are GitHub Desktop's usual clone folder and the Downloads folder of whoever is signed in
LOCAL_REPO_DIR = _setting("AUDIT_REPO_DIR", "repo_dir",
                          os.path.join("~", "Documents", "GitHub", "ipeng-config-backup"), path=True)
OUTPUT_DIR = _setting("AUDIT_OUTPUT_DIR", "output_dir", os.path.join("~", "Downloads"), path=True)
# The separate Curveball Tools toolkit (right-click a Curveball device > Curveball Tools). The folder is only read, never
# changed. curveball_python: the Python that has paramiko / requests installed for those tools ("" = the first python or
# py on your PATH, the same one "Start Curveball Tools.bat" uses).
CURVEBALL_DIR = _setting("CURVEBALL_TOOLS_DIR", "curveball_tools_dir",
                         os.path.join("~", "Documents", "GitHub", "Curveball-Tools"), path=True)
CURVEBALL_PYTHON = _setting("CURVEBALL_PYTHON", "curveball_python", "", path=True)
# Optional regex for the line that starts the "display set" half of a config file (the viewer and Compare show only the
# bracketed Juniper half unless you tick the box). Empty = find it automatically (first run of 'set ...' lines).
DISPLAY_SET_MARKER = _setting("DISPLAY_SET_MARKER", "display_set_marker", "")
# Extra NetBox role names for the Device Type column, e.g. {"provider edge": "Router"} (Router / Switch / Firewall)
DEVICE_ROLE_MAP = {str(k): str(v) for k, v in (_CFG.get("device_role_map") or {}).items()} \
    if isinstance(_CFG.get("device_role_map"), dict) else {}

SEARCH_PATTERN = ""  # Default line to audit (blank = none; the GUI starts with an empty box)

# Only files with these extensions are audited. "" = no extension. None = audit every file.
ALLOWED_EXTENSIONS = None  # None = audit every file (device files like 'mgmtr01.atl3' have odd "extensions")
# Repo housekeeping files (catalog-info.yaml, README.md, .gitkeep ...): left out completely - not audited, not
# listed anywhere, not counted. (Binary files are still listed under Skipped, found by a content check.)
IGNORED_EXTENSIONS = {".md", ".yml", ".yaml", ".json", ".png", ".jpg", ".gif", ".pdf", ".zip", ".gz",
                      ".gitignore", ".gitattributes", ".gitkeep", "codeowners"}

try:  # memory cap for the decoded-text cache that makes repeat audits skip the disk (0 turns it off)
    TEXT_CACHE_MB = int(_setting("AUDIT_TEXT_CACHE_MB", "text_cache_mb", 256))
    if TEXT_CACHE_MB < 0:
        raise ValueError
except ValueError:
    TEXT_CACHE_MB = 256
    CONFIG_PROBLEMS.append("text_cache_mb must be a whole number of megabytes (0 turns the cache off) - using 256")
DEFAULT_THEME = _setting("AUDIT_THEME", "theme", "light").strip().lower()  # 'light' or 'dark' until you pick
if DEFAULT_THEME not in ("light", "dark"):
    CONFIG_PROBLEMS.append("theme must be \"light\" or \"dark\" - using light")
    DEFAULT_THEME = "light"
READ_WORKERS = 12  # files read in parallel: hides per-file open latency (antivirus scans every open on Windows)
DEVICE_CACHE = os.path.join(APP_DIR, "device_cache.json")      # remembered hostname/loopback/model per file
NETBOX_CACHE = os.path.join(APP_DIR, "netbox_cache.json")      # written by netbox_sync.py
