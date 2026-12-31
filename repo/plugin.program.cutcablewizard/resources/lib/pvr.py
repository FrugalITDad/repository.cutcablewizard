"""
Live TV client priorities for the Admin build.

Kodi keeps the priority of each Live TV add-on (PVR & Live TV > General > Client
priorities) in its TV database. That database is never part of a build and a
full install deletes it, so the priorities went back to 0 every time. Here they
are kept in admin_config.json, which survives installs, and put back when they
differ. The higher number is listed first. Kodi reads them when it starts.
"""
import contextlib
import glob
import os
import re
import sqlite3
import time

import xbmc
import xbmcaddon
import xbmcgui

from resources.lib import updates
from resources.lib.updates import log

DEFAULTS   = {'pvr.hdhomerun': 2, 'pvr.iptvsimple': 1}
CONFIG_KEY = 'pvr_priorities'
HIGHEST    = 99


def is_admin_build():
    return updates.get_installed_info()[0] == updates.ADMIN_BUILD_ID


def wanted():
    """{add-on id: priority}: the defaults, with any changes made in the menu."""
    saved = updates.get_config_value(CONFIG_KEY)
    return {**DEFAULTS, **(saved if isinstance(saved, dict) else {})}


def _tv_db():
    """Kodi's current TV database (the newest one, if older ones were left behind)."""
    found = [(int(m.group(1)), path)
             for path in glob.glob(os.path.join(glob.escape(updates.HOME), 'userdata', 'Database', 'TV*.db'))
             for m in [re.search(r'TV(\d+)\.db$', path)] if m]
    return max(found)[1] if found else None


def _is_quiet(path, seconds):
    """True if Kodi isn't saving channels: nothing half-written, no change for a while."""
    if os.path.exists(path + '-journal'):
        return False
    times = [os.path.getmtime(p) for p in (path, path + '-wal') if os.path.exists(p)]
    return bool(times) and abs(time.time() - max(times)) >= seconds


def _name(addon_id):
    """The add-on's name, or None if it isn't installed and enabled."""
    try:
        return xbmcaddon.Addon(addon_id).getAddonInfo('name')
    except Exception:
        return None


def _stored(path):
    """{add-on id: [priority of each of its configurations]} from the TV database."""
    stored = {}
    with contextlib.closing(sqlite3.connect(path, timeout=5)) as con:
        for addon_id, priority in con.execute("SELECT sAddonID, iPriority FROM clients"):
            if addon_id:
                stored.setdefault(addon_id, []).append(priority)
    return stored


def apply(quiet_seconds=20):
    """
    Puts the wanted priorities in the TV database. Returns the number of
    entries changed, or None if Kodi is still using it (try again later).
    """
    path = _tv_db()
    if not path or not _is_quiet(path, quiet_seconds):
        return None
    try:
        goal = wanted()
        if all(p == goal[a] for a, ps in _stored(path).items() if a in goal for p in ps):
            return 0
        with contextlib.closing(sqlite3.connect(path, timeout=5)) as con, con:
            changed = sum(con.execute(
                "UPDATE clients SET iPriority=? WHERE sAddonID=? AND iPriority IS NOT ?",
                (priority, addon_id, priority)).rowcount for addon_id, priority in goal.items())
        log(f"Live TV client priorities: {changed} set to {goal}.")
        return changed
    except sqlite3.Error as e:
        log(f"Could not set the Live TV client priorities: {e}", xbmc.LOGWARNING)
        return None


def keep_priorities():
    """Called by the service on the Admin build. Returns True once there is nothing left to do."""
    changed = apply()
    if changed:
        xbmcgui.Dialog().notification("CutCable Wizard", "Live TV order set. Restart Kodi to use it.",
                                      xbmcgui.NOTIFICATION_INFO, 8000)
    return changed is not None


def menu():
    """Admin Settings > Live TV Client Priorities."""
    dialog = xbmcgui.Dialog()
    goal, before = wanted(), wanted()
    path = _tv_db()
    try:
        stored = _stored(path) if path else {}
    except sqlite3.Error:
        stored = {}
    names = {a: _name(a) for a in set(stored) | set(goal)}
    ids = [a for a in names if names[a]]
    if not ids:
        dialog.ok("Live TV Client Priorities", "No Live TV add-ons are switched on.")
        return
    def shown(addon_id):                               # not set here: what Kodi has
        return goal.get(addon_id, (stored.get(addon_id) or [0])[0] or 0)

    while True:
        ids.sort(key=lambda a: (-shown(a), names[a]))
        choice = dialog.select("Live TV Client Priorities (highest is listed first)",
                               [f"{names[a]}: {shown(a)}" for a in ids] + ["[B]Save[/B]"])
        if choice < 0:
            return
        if choice == len(ids):
            break
        value = dialog.numeric(0, f"Priority for {names[ids[choice]]}", str(shown(ids[choice])))
        if value.isdigit():
            goal[ids[choice]] = min(int(value), HIGHEST)
    if goal != before and not updates.set_config_value(CONFIG_KEY, goal):
        dialog.ok("Live TV Client Priorities", "The priorities could not be saved.")
        return
    changed = apply(quiet_seconds=3)
    if changed is None:
        text = ("Saved. Kodi is busy with Live TV right now, so they will be set in a few minutes. "
                "You'll see a message when it's time to restart Kodi.")
    elif changed:
        text = "Saved. Restart Kodi to use the new order."
    else:
        text = "These priorities are already set."
    dialog.ok("Live TV Client Priorities", text)
