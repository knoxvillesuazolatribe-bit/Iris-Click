"""Windows apps "Open ..." may start: what Windows itself lists in the Start menu (desktop and Store apps).

The list comes from Windows (shell:AppsFolder), never from speech: a spoken name only picks an
entry, and the entry is started by the id Windows gave it. There is no command line, no
arguments and no path from the user, so speech cannot run anything that is not on the list.
Uninstallers, installers, documents, web links and tools that change the system are left out.

Scanning takes about a second, so it runs on its own thread and the result is kept.
"""

import logging
import os
import re
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from app.voice.commands import normalize

logger = logging.getLogger("irisclick.voice.apps")

REFRESH_S = 600.0
PREFIX = "shell:AppsFolder\\"
SKIP_NAME = re.compile(
    r"\b(uninstall\w*|install\w*|setup|remove|readme|help|license|release notes|documentation|docs|manuals?|faqs?|"
    r"website|support|examples?|history|updates?|configure|promotion|stop irisclick|irisclick)\b", re.I)
# Tools that change or expose the computer: never by voice, where one misheard word could do harm.
BLOCKED = re.compile(
    r"^(run|registry editor|regedit|services|component services|computer management|task scheduler|event viewer|"
    r"disk cleanup|defragment.*|dfrgui|recovery ?drive|system configuration|iscsi.*|odbc.*|windows defender firewall.*|"
    r"windows security|windows tools|administrative tools|remote desktop connection|quick assist|anydesk|teamviewer.*|"
    r"windows backup|.*memory diagnostics?.*|security configuration.*|local security policy|windows powershell.*|"
    r"steps recorder|power automate)$", re.I)
SKIP_ID = re.compile(r"://|\.(html?|chm|url|txt|pdf|bat|cmd|ps1|vbs|js|msc)$|^[a-z][a-z0-9+.-]+:[^\\]", re.I)
SAFE_ID = re.compile(r"^[^\"<>|\r\n\t*?]{1,400}$")
# extra spoken names -> the name Windows lists
ALIASES = {
    "chrome": "google chrome", "edge": "microsoft edge", "vs code": "visual studio code", "v s code": "visual studio code",
    "file manager": "file explorer", "files": "file explorer", "my files": "file explorer", "explorer": "file explorer",
    "cmd": "command prompt", "microsoft teams": "teams", "teams": "microsoft teams", "zoom": "zoom workplace",
    "microsoft word": "word", "microsoft excel": "excel", "microsoft powerpoint": "powerpoint", "power point": "powerpoint",
    "calc": "calculator", "note pad": "notepad", "ms paint": "paint", "microsoft paint": "paint",
    "windows settings": "settings", "messenger desktop": "messenger", "messenger app": "messenger",
    "obs": "obs studio", "windows terminal": "terminal", "store": "microsoft store",
}


@dataclass(frozen=True)
class InstalledApp:
    label: str
    app_id: str


def acceptable(name: str, app_id: str) -> bool:
    return bool(normalize(name)) and not SKIP_NAME.search(name) and not BLOCKED.match(name.strip()) \
        and not SKIP_ID.search(app_id) and bool(SAFE_ID.match(app_id))


def _scan() -> list[tuple[str, str]]:
    """(name, id) of every Start menu app, from Windows. Runs on a worker thread."""
    if sys.platform != "win32":
        return []
    import comtypes
    import comtypes.client as cc

    comtypes.CoInitialize()
    try:
        items = cc.CreateObject("Shell.Application", dynamic=True).NameSpace("shell:AppsFolder").Items()
        return [(str(items.Item(i).Name), str(items.Item(i).Path)) for i in range(items.Count)]
    finally:
        comtypes.CoUninitialize()


def _open(target: str) -> None:
    os.startfile(target)  # noqa: S606 - an id from Windows' own list, checked in launch()


scanner: Callable[[], list[tuple[str, str]]] = _scan  # replaced in tests
opener: Callable[[str], None] = _open

_lock = threading.Lock()
_apps: dict[str, InstalledApp] = {}
_scanned_at = float("-inf")
_scanning = False
version = 0  # goes up when the list changes


def build(rows: list[tuple[str, str]]) -> dict[str, InstalledApp]:
    """Spoken name -> app, with the everyday names ("chrome", "vs code") added."""
    found: dict[str, InstalledApp] = {}
    for name, app_id in rows:
        if acceptable(name, app_id):
            found.setdefault(normalize(name), InstalledApp(" ".join(name.split()), app_id))
    for alias, name in ALIASES.items():
        if name in found:
            found.setdefault(alias, found[name])
    return found


def refresh() -> None:
    """Scans now (call from a background thread)."""
    global _apps, _scanned_at, _scanning, version
    try:
        found = build(scanner())
    except Exception:  # noqa: BLE001 - no app list is not a reason to stop voice commands
        logger.exception("Installed-app scan failed")
        found = {}
    with _lock:
        if found and found != _apps:
            _apps = found
            version += 1
        _scanned_at, _scanning = time.monotonic(), False


def installed() -> dict[str, InstalledApp]:
    """The apps found so far; starts a background scan when there is none or it is old."""
    global _scanning
    with _lock:
        stale = time.monotonic() - _scanned_at > REFRESH_S
        if stale and not _scanning:
            _scanning = True
            threading.Thread(target=refresh, name="irisclick-apps", daemon=True).start()
        return dict(_apps)


def launch(app_id: str) -> InstalledApp:
    """Starts an app by the id Windows listed; anything else is refused."""
    with _lock:
        app = next((a for a in _apps.values() if a.app_id == app_id), None)
    if app is None or not acceptable(app.label, app.app_id):
        raise PermissionError("That app is not on this computer's list.")
    opener(PREFIX + app.app_id)
    return app
