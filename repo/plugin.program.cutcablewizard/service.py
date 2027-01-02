import xbmc, xbmcaddon, xbmcgui, xbmcvfs, os, json, time
from resources.lib import updates, inplace, pvr

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
HOME       = xbmcvfs.translatePath("special://home/")

FIRSTRUN_FILE       = updates.FIRSTRUN_FILE
FIRSTRUN_STEPS_FILE = updates.FIRSTRUN_STEPS_FILE

# How long to wait after boot before showing any setup dialog (seconds).
# On every start Aeon Nox Silvo runs Skin Shortcuts, which rebuilds the menus
# if needed and then reloads the skin - and a reload closes any open dialog.
BOOT_MIN_WAIT    = 15     # never start sooner than this
BOOT_QUIET       = 8      # menu check finished, and nothing going on for this long
BOOT_NORMAL_WAIT = 45     # used when the menu check wasn't seen
BOOT_MAX_WAIT    = 180    # menus were being built: stop waiting after this


# ---------------------------------------------------------------------------
# Shared Helpers
# ---------------------------------------------------------------------------
set_kodi_setting   = updates.set_kodi_setting
get_json           = updates.get_json
get_installed_info = updates.get_installed_info


def enable_addon(addon_id):
    """Enables an addon via JSON-RPC."""
    xbmc.executeJSONRPC(json.dumps({
        "jsonrpc": "2.0",
        "method": "Addons.SetAddonEnabled",
        "params": {"addonid": addon_id, "enabled": True},
        "id": 1
    }))
    xbmc.log(f"[CutCableWizard] Enabled addon: {addon_id}", xbmc.LOGINFO)


def disable_addon(addon_id):
    """Disables an addon via JSON-RPC so it no longer prompts on startup."""
    xbmc.executeJSONRPC(json.dumps({
        "jsonrpc": "2.0",
        "method": "Addons.SetAddonEnabled",
        "params": {"addonid": addon_id, "enabled": False},
        "id": 1
    }))
    xbmc.log(f"[CutCableWizard] Disabled addon: {addon_id}", xbmc.LOGINFO)


def is_addon_present(addon_id):
    """Returns True if the addon exists in Kodi regardless of enabled state."""
    result = xbmc.executeJSONRPC(json.dumps({
        "jsonrpc": "2.0",
        "method": "Addons.GetAddonDetails",
        "params": {"addonid": addon_id, "properties": ["enabled"]},
        "id": 1
    }))
    try:
        data = json.loads(result)
        return 'error' not in data and 'addon' in data.get('result', {})
    except Exception:
        return False


def is_skin_busy(monitor):
    """Returns True while the skin is still loading or library is scanning."""
    return (
        xbmc.getCondVisibility("Window.IsActive(busydialog)") or
        xbmc.getCondVisibility("Window.IsActive(10101)") or
        xbmc.getCondVisibility("Library.IsScanningVideo")
    )


def wait_for_settings_dialog(monitor):
    """Block until the addon settings dialog is dismissed."""
    xbmc.sleep(2000)
    while xbmc.getCondVisibility("Window.IsActive(addonsettings)"):
        if monitor.waitForAbort(1):
            break


# ---------------------------------------------------------------------------
# IPTV Guide Sync (used by First Run and by post-update restore)
# ---------------------------------------------------------------------------
IPTV_MERGE_DATA   = os.path.join(HOME, 'userdata', 'addon_data', 'plugin.program.iptv.merge')
IPTV_ATTEMPTS     = os.path.join(HOME, 'iptv_sync_attempts.txt')
IPTV_MAX_ATTEMPTS = 2       # Kodi closed during the sync this many times -> stop forcing it
IPTV_TIMEOUT      = 600     # longest we wait for a merge to finish (seconds)
IPTV_START_WAIT   = 90      # ask IPTV Merge for a merge only if none started by then


def _read_attempts():
    try:
        with open(IPTV_ATTEMPTS) as f:
            return int(f.read().strip() or 0)
    except Exception:
        return 0


def _write_attempts(n):
    try:
        if n:
            with open(IPTV_ATTEMPTS, 'w') as f:
                f.write(str(n))
        elif os.path.exists(IPTV_ATTEMPTS):
            os.remove(IPTV_ATTEMPTS)
    except Exception:
        pass


def _merge_outputs(since):
    """(playlist, epg) -> size if rewritten after `since`, else None."""
    out = []
    for name in ('playlist.m3u8', 'epg.xml'):
        path = os.path.join(IPTV_MERGE_DATA, name)
        try:
            st = os.stat(path)
            out.append(st.st_size if st.st_mtime >= since - 2 else None)
        except OSError:
            out.append(None)
    return tuple(out)


def _merge_started(since):
    """True once a merge is running (working files) or has written output."""
    if any(v is not None for v in _merge_outputs(since)):
        return True
    try:
        tmp = os.path.join(IPTV_MERGE_DATA, 'tmp')
        return any(os.path.getmtime(os.path.join(tmp, f)) >= since - 2 for f in os.listdir(tmp))
    except OSError:
        return False


def run_iptv_sync(monitor, title):
    """
    Enables IPTV Merge, which then merges by itself, and waits until the
    merge has actually written its playlist and guide (instead of a fixed
    timer), so nothing else starts while Kodi is busy loading the guide.
    A merge is only requested if none has started after IPTV_START_WAIT.

    A merge that makes Kodi close is counted; after IPTV_MAX_ATTEMPTS such
    closes on this device setup skips the guide and leaves IPTV Merge off
    (enabling it would start the same merge), so setup can finish.
    Returns True when the merge finished.
    """
    attempts = _read_attempts()
    if attempts >= IPTV_MAX_ATTEMPTS:
        # Enabling IPTV Merge starts a merge straight away, so on this device
        # it stays off - otherwise Kodi would close again on every start.
        xbmc.log(f"[CutCableWizard] IPTV sync: Kodi closed during {attempts} earlier "
                 "syncs on this device; leaving IPTV Merge off.", xbmc.LOGWARNING)
        _write_attempts(0)
        xbmcgui.Dialog().ok(
            title,
            "Kodi closed twice on this device while building the Live TV "
            "guide, so setup has skipped it and left IPTV Merge switched off.\n\n"
            "Everything else is set up. To try the guide again later, open "
            "the [B]CutCable Wizard[/B] and run [B]First Run Setup[/B].")
        return False

    # Let the home screen, widgets and the skin's menu build finish first:
    # the merge and the guide load that follows it are the heaviest work
    # of the whole setup.
    while is_skin_busy(monitor):
        if monitor.waitForAbort(2):
            return False
    if monitor.waitForAbort(5):
        return False

    _write_attempts(attempts + 1)          # cleared again once the merge finishes
    started = time.time()
    # IPTV Merge starts a merge by itself as soon as it is enabled (a new
    # install has no guide files yet), and Live TV asks it for channels
    # too. Asking for another merge on top made two run at once on slower
    # devices (they share a working folder) - so only ask if none starts.
    enable_addon("plugin.program.iptv.merge")
    requested = False
    dp = xbmcgui.DialogProgress()
    dp.create(title, "Syncing Live TV Guide...")
    done, last, stable = False, None, 0
    for i in range(IPTV_TIMEOUT):
        if monitor.waitForAbort(1) or dp.iscanceled():
            break
        if not requested and i >= IPTV_START_WAIT and not _merge_started(started):
            xbmc.log("[CutCableWizard] IPTV sync: no automatic merge started; "
                     "requesting one.", xbmc.LOGINFO)
            xbmc.executebuiltin("RunPlugin(plugin://plugin.program.iptv.merge/?_=merge)")
            requested = True
        cur = _merge_outputs(started)
        if cur[0] is not None and (cur[1] is not None or i > 120):
            stable = stable + 1 if cur == last else 0
            if stable >= 5:                 # files written and no longer growing
                done = True
                break
        last = cur
        pct = min(95, int(i * 100 / 180))
        dp.update(pct, "Building your Live TV channels and guide...\n"
                       f"This can take a few minutes on smaller devices ({i}s)")
    if done:
        # IPTV Merge restarts the PVR client to load the new guide; give it
        # a moment before the next dialog appears.
        dp.update(100, "Loading the new guide...")
        for _ in range(10):
            if monitor.waitForAbort(1):
                break
        _write_attempts(0)
        xbmc.log(f"[CutCableWizard] IPTV sync finished in {int(time.time() - started)}s.",
                 xbmc.LOGINFO)
    else:
        _write_attempts(0)                 # stopped by the user / timed out, not a crash
        xbmc.log("[CutCableWizard] IPTV sync: no finished merge seen; continuing.",
                 xbmc.LOGWARNING)
    dp.close()
    return done


# ---------------------------------------------------------------------------
# Device-specific (compiled) add-ons
# ---------------------------------------------------------------------------
def fix_platform_addons(monitor):
    """
    Replaces compiled add-ons built for another device (e.g. the Fire TV's
    32-bit Live TV add-on on a 64-bit Google TV) with the right version from
    the official Kodi repository. Settings in addon_data are left untouched.
    Returns True if anything was changed.
    """
    if updates.platform_check_done():
        return False
    bad = updates.find_incompatible_addons()
    if not bad:
        updates.mark_platform_checked()
        return False
    _tags, device = updates.this_platform()
    names = [updates.FRIENDLY_ADDON_NAMES.get(a, a) for a in bad]
    xbmc.log(f"[CutCableWizard] Add-ons built for another device: {bad} (this is {device}, "
             f"platform tags {sorted(_tags)})", xbmc.LOGINFO)

    xbmcgui.Dialog().ok(
        "Setting Up For This Device",
        f"This build was made on a Fire TV. This device ({device}) needs its own "
        "version of:\n\n  - " + "\n  - ".join(names) + "\n\n"
        "They will be downloaded from the official Kodi repository. Your Live TV "
        "and streaming settings are kept.\n\n"
        "If Kodi asks you to confirm an install, choose [B]Yes[/B]."
    )

    updates.remove_addon_folders(bad)
    xbmc.executebuiltin('UpdateLocalAddons', True)
    monitor.waitForAbort(3)

    dp = xbmcgui.DialogProgress()
    dp.create("Setting Up For This Device", "Preparing...")
    failed = []
    for i, addon_id in enumerate(bad):
        if monitor.abortRequested():
            break
        label = updates.FRIENDLY_ADDON_NAMES.get(addon_id, addon_id)
        dp.update(int(i * 100 / len(bad)), f"Installing {label}...")
        if not is_addon_present(addon_id):
            dp.close()
            xbmc.executebuiltin(f'InstallAddon({addon_id})', True)
            dp.create("Setting Up For This Device", f"Installing {label}...")
            for _ in range(120):                      # wait up to 2 minutes
                if is_addon_present(addon_id) or monitor.waitForAbort(1):
                    break
        if is_addon_present(addon_id):
            enable_addon(addon_id)
        else:
            failed.append(label)
    dp.close()

    if failed:
        xbmc.log(f"[CutCableWizard] Could not install for this device: {failed}", xbmc.LOGWARNING)
        linux = "\n\nOn Linux, install these with your system's package manager (e.g. kodi-pvr-iptvsimple)." \
                if device == "Linux" else ""
        xbmcgui.Dialog().ok(
            "Some Add-ons Not Installed",
            "These could not be installed automatically:\n\n  - " + "\n  - ".join(failed) +
            "\n\nInstall them from Add-ons > Install from repository > Kodi Add-on "
            "repository." + linux)
    return True


# ---------------------------------------------------------------------------
# Post-Update Restore
# ---------------------------------------------------------------------------
def is_menu_building():
    """True while Skin Shortcuts checks or rebuilds the skin's menus."""
    return xbmcgui.Window(10000).getProperty("skinshortcuts-isrunning") == "True"


def wait_for_menus(monitor):
    """
    Waits until Skin Shortcuts has finished and the screen has been quiet for
    BOOT_QUIET seconds. If it is never seen running, waits BOOT_NORMAL_WAIT.
    Returns False on abort.
    """
    started = time.monotonic()
    quiet_since, seen = started, False
    while True:
        now      = time.monotonic()
        building = is_menu_building()
        seen     = seen or building
        if building or is_skin_busy(monitor):
            quiet_since = now
        elapsed = now - started
        if seen and elapsed >= BOOT_MIN_WAIT and now - quiet_since >= BOOT_QUIET:
            break
        if elapsed >= (BOOT_MAX_WAIT if seen else BOOT_NORMAL_WAIT):
            break
        if monitor.waitForAbort(0.25):
            return False
    xbmc.log(f"[CutCableWizard] Boot wait: {int(elapsed)}s (menu check "
             f"{'seen' if seen else 'not seen'}).", xbmc.LOGINFO)
    return True


def wait_for_boot(monitor):
    """
    Waits for the skin's menus, then for busy states and any dialog an add-on
    opened at startup (e.g. a login), up to 10 minutes. Returns False on abort.
    """
    if not wait_for_menus(monitor):
        return False
    while is_skin_busy(monitor):
        if monitor.waitForAbort(5):
            return False
    waited = 0
    while xbmc.getCondVisibility("System.HasModalDialog(true)") and waited < 600:
        if monitor.waitForAbort(2):
            return False
        waited += 2
        if waited % 30 == 0:
            xbmc.log(f"[CutCableWizard] Boot wait: a dialog is still open ({waited}s).",
                     xbmc.LOGINFO)
    return True


def apply_post_update(monitor, standalone):
    """
    Finishes a same-build update: re-applies the Kodi settings and addon
    enabled states captured before the wipe (addon_data files were already
    copied back by the installer) and re-runs the Live TV guide sync.
    When `standalone` is True (no First Run steps pending) this handles the
    boot wait and shows a completion message itself.
    """
    state = updates.read_post_update()
    if not state:
        return

    if standalone:
        xbmc.log("[CutCableWizard] Post-update: waiting for skin to settle.", xbmc.LOGINFO)
        if not wait_for_boot(monitor):
            return
        xbmc.executebuiltin('ReplaceWindow(10000)')
        fix_platform_addons(monitor)

    for key, value in state.get('settings', {}).items():
        set_kodi_setting(key, value)
        xbmc.log(f"[CutCableWizard] Post-update: restored setting {key}", xbmc.LOGINFO)
    if state.get('settings', {}).get(updates.SUBTITLE_SETTING) == 'none':
        updates.set_auto_subtitle_search(False)     # the build ships with it on

    for addon_id, enabled in state.get('addons', {}).items():
        if is_addon_present(addon_id):
            (enable_addon if enabled else disable_addon)(addon_id)

    if state.get('iptv_sync'):
        run_iptv_sync(monitor, "Update: Refreshing Live TV Guide")

    updates.clear_post_update()
    xbmc.log("[CutCableWizard] Post-update restore complete.", xbmc.LOGINFO)

    if standalone:
        updates.save_kodi_settings()
        xbmcgui.Dialog().ok(
            "Update Complete",
            f"[B]{state.get('name', 'Your build')} v{state.get('version', '')}[/B] "
            "is ready and your previous setup settings have been kept.\n\n"
            "To change them, open the CutCable Wizard and choose "
            "[B]First Run Setup[/B]."
        )


# ---------------------------------------------------------------------------
# First Run Setup
# ---------------------------------------------------------------------------
def read_firstrun_steps():
    """
    Reads firstrun_steps.txt and returns a set of allowed step names,
    or None if the file does not exist (meaning run all steps).

    Step names used in run_first_time_setup():
      subtitles, audio, weather, device_name, iagl, iptv_sync, reauthorize
    ('buffer' is retired: the video buffer is now set automatically.)
    """
    if not os.path.exists(FIRSTRUN_STEPS_FILE):
        return None
    try:
        with open(FIRSTRUN_STEPS_FILE, 'r') as f:
            steps = {s.strip() for s in f.read().strip().split(',') if s.strip()}
        xbmc.log(f"[CutCableWizard] firstrun_steps filter: {steps}", xbmc.LOGINFO)
        return steps if steps else None
    except Exception:
        return None


REAUTHORIZE = 'script.module.reauthorize'
# The setting ReAuthorize fills in for each service you're signed in to
REAUTHORIZE_SIGNINS = {
    'realdebrid.token': 'Real-Debrid', 'premiumize.token': 'Premiumize', 'alldebrid.token': 'AllDebrid',
    'torbox.token': 'TorBox', 'easydebrid.token': 'Easy Debrid', 'offcloud.token': 'OffCloud',
    'debridlink.token': 'Debrid-Link', 'linksnappy.username': 'Linksnappy', 'easynews.username': 'Easynews',
    'trakt.token': 'Trakt', 'simkl.token': 'Simkl', 'mdb.api.key': 'MDBList', 'tmdb.api.key': 'TMDB',
}


def reauthorize_signins():
    """Names of the services ReAuthorize is signed in to on this device."""
    try:
        addon = xbmcaddon.Addon(REAUTHORIZE)
        return [name for key, name in REAUTHORIZE_SIGNINS.items() if addon.getSetting(key).strip()]
    except Exception as e:
        xbmc.log(f"[CutCableWizard] Could not read ReAuthorize's sign-ins: {e}", xbmc.LOGWARNING)
        return []


def open_reauthorize(title):
    """
    The last thing First Run Setup does. ReAuthorize closes and re-opens its
    screen around every sign-in, so nothing here waits for it to be finished.
    """
    dialog, signed_in = xbmcgui.Dialog(), reauthorize_signins()
    if signed_in:
        if not dialog.yesno(title,
                            f"Already signed in: [B]{', '.join(signed_in)}[/B].\n\n"
                            "Open ReAuthorize to check them or add more?"):
            return
    else:
        dialog.ok(title,
                  "ReAuthorize will open now. Sign in to each of your services there, not inside the "
                  "individual add-ons.\n\nPress Back when you're done.")
    xbmc.executebuiltin(f'RunScript({REAUTHORIZE})')


def run_first_time_setup(monitor):
    """
    Runs the interactive setup wizard.
    Called when firstrun.txt exists (written by install_build or Re-run Setup).
    The trigger file is deleted ONLY after full completion so a crash
    mid-setup re-triggers setup on the next Kodi boot.

    If firstrun_steps.txt exists only the listed steps are shown.
    The step counter (X/Y) is computed from the active steps.
    """

    if not wait_for_boot(monitor) or not os.path.exists(FIRSTRUN_FILE):
        return

    xbmc.executebuiltin('ReplaceWindow(10000)')
    dialog = xbmcgui.Dialog()

    # ── Update that added new steps: re-apply kept settings first ─────────
    apply_post_update(monitor, standalone=False)

    # ── Replace add-ons compiled for a different device (before IPTV sync) ─
    fix_platform_addons(monitor)

    # ── Determine which steps are active for this build ───────────────────
    ALL_STEPS = updates.ALL_STEPS

    allowed = read_firstrun_steps()
    active  = [s for s in ALL_STEPS if allowed is None or s in allowed]
    if 'reauthorize' in active and not is_addon_present(REAUTHORIZE):
        active.remove('reauthorize')
    total   = len(active)

    build_id_now, _ = get_installed_info()
    finished = []

    def mark_done(step):
        """
        Saves progress after each step: a step that is finished is not
        asked again if Kodi closes later in setup (e.g. during the guide
        sync), only the steps still left are.
        """
        if step not in active or step in finished:
            return
        finished.append(step)
        remaining = [s for s in active if s not in finished]
        try:
            if remaining:
                with open(FIRSTRUN_STEPS_FILE, 'w') as f:
                    f.write(','.join(remaining))
            if build_id_now:
                previous = updates.read_completed_firstrun(build_id_now) or []
                updates.write_completed_firstrun(build_id_now, set(previous) | set(finished))
        except Exception as e:
            xbmc.log(f"[CutCableWizard] First Run: could not save progress: {e}",
                     xbmc.LOGWARNING)

    def n(step_name):
        return active.index(step_name) + 1 if step_name in active else 0

    xbmc.log(f"[CutCableWizard] First Run active steps ({total}): {active}", xbmc.LOGINFO)

    # ── Step: Subtitles ───────────────────────────────────────────────────
    if 'subtitles' in active:
        want = dialog.yesno(
            f"Setup ({n('subtitles')}/{total}): Subtitles",
            "Show subtitles automatically?")
        if not updates.set_subtitles(want):
            xbmc.log("[CutCableWizard] Subtitles: Kodi did not accept the change.",
                     xbmc.LOGWARNING)

    mark_done('subtitles')

    # ── Step: Sound ───────────────────────────────────────────────────────
    # TV speakers: plain stereo (the build default). Soundbar / receiver:
    # Dolby Digital passthrough plus "transcode to Dolby Digital", so 5.1
    # from any source arrives as Dolby Digital - supported by virtually every
    # soundbar, receiver and TV ARC connection. DTS, Dolby Digital Plus and
    # lossless formats stay off (they go silent on equipment that lacks them;
    # Kodi converts them to Dolby Digital instead).
    if 'audio' in active:
        title  = f"Setup ({n('audio')}/{total}): Sound"
        choice = dialog.select(f"{title} - how do you listen to this TV?", [
            "TV speakers or headphones",
            "Soundbar or AV receiver (surround sound)",
        ])
        if choice == 0:
            set_kodi_setting("audiooutput.passthrough", False)
        elif choice == 1:
            ok = set_kodi_setting("audiooutput.passthrough", True)
            if ok:
                set_kodi_setting("audiooutput.ac3passthrough", True)
                set_kodi_setting("audiooutput.ac3transcode", True)
                dialog.ok(title,
                          "Surround sound is on.\n\n"
                          "If a video ever plays with [B]no sound[/B], go to Settings > "
                          "System > Audio and turn off [B]Allow passthrough[/B].")
            else:
                dialog.ok(title,
                          "This device can't send surround sound to a soundbar or "
                          "receiver, so standard sound will be used.")
            xbmc.log(f"[CutCableWizard] Sound: passthrough {'on' if ok else 'not available'}.",
                     xbmc.LOGINFO)

    mark_done('audio')

    weather_opened = False

    # ── Step: Weather ─────────────────────────────────────────────────────
    if 'weather' in active:
        if dialog.yesno(
            f"Setup ({n('weather')}/{total}): Weather",
            "Would you like to configure your weather location?"
        ):
            dialog.ok(
                "Weather Setup",
                "The Multi Weather settings will now open.\n\n"
                "Enter your [B]zip code[/B] or [B]city name[/B] in the "
                "location field, then close settings to continue."
            )
            weather_opened = True
            xbmc.executebuiltin("Addon.OpenSettings(weather.multi)")
            wait_for_settings_dialog(monitor)

    mark_done('weather')

    # ── Step: Device Name ─────────────────────────────────────────────────
    if 'device_name' in active:
        dialog.ok(
            f"Setup ({n('device_name')}/{total}): Device Name",
            "Setting a unique device name helps identify this Kodi instance "
            "on your network.\n\n"
            "This is especially important if you plan to [B]cast media[/B] to "
            "this device or if you have [B]multiple Kodi devices[/B] in your "
            "home — each device should have its own name (e.g. Kodi-LivingRoom, "
            "Kodi-Bedroom) so they can be told apart.\n\n"
            "You will be prompted to enter a name on the next screen."
        )
        name = dialog.input(
            f"Setup ({n('device_name')}/{total}): Device Name",
            defaultt="Kodi-LivingRoom"
        ).strip()
        if name:
            set_kodi_setting("services.devicename", name)

    mark_done('device_name')

    # ── Step: IAGL Archive.org ────────────────────────────────────────────
    if 'iagl' in active:
        if is_addon_present("plugin.program.iagl"):
            if dialog.yesno(
                f"Setup ({n('iagl')}/{total}): IAGL Gaming",
                "Would you like to configure Archive.org for the IAGL Gaming addon?\n\n"
                "You will need your Archive.org account credentials."
            ):
                dialog.ok(
                    "IAGL - Archive.org Setup",
                    "The IAGL addon settings will now open.\n\n"
                    "Navigate to the [B]Downloading[/B] section on the left and "
                    "enter your Archive.org username and password, then close "
                    "settings to continue."
                )
                xbmc.executebuiltin("Addon.OpenSettings(plugin.program.iagl)")
                wait_for_settings_dialog(monitor)
        else:
            xbmc.log("[CutCableWizard] plugin.program.iagl not found – skipping.", xbmc.LOGINFO)

    mark_done('iagl')

    # ── Step: IPTV Guide Sync ─────────────────────────────────────────────
    if 'iptv_sync' in active:
        run_iptv_sync(monitor, f"Setup ({n('iptv_sync')}/{total}): IPTV Guide Sync")

    mark_done('iptv_sync')

    # ── Record which steps are done so future updates can skip them ───────
    build_id, _ = get_installed_info()
    if build_id:
        previous = updates.read_completed_firstrun(build_id) or []
        updates.write_completed_firstrun(build_id, set(previous) | set(active))

    # ── Cleanup & finish ──────────────────────────────────────────────────
    for trigger in [FIRSTRUN_FILE, FIRSTRUN_STEPS_FILE]:
        try:
            if os.path.exists(trigger):
                os.remove(trigger)
        except Exception:
            pass

    updates.save_kodi_settings()
    dialog.ok(
        "Setup Complete",
        "Your CordCutter build is fully configured and ready to use!\n\n"
        + ("[B]Note:[/B] Your weather location will not appear until the next "
           "time you restart Kodi.\n\n" if weather_opened else "") +
        ("One last thing: your sign-ins." if 'reauthorize' in active else "Enjoy your new setup.")
    )
    xbmc.log("[CutCableWizard] First Run setup complete.", xbmc.LOGINFO)

    # ── Step: Sign-ins (last, after everything else is saved) ─────────────
    if 'reauthorize' in active:
        open_reauthorize(f"Setup ({n('reauthorize')}/{total}): Sign-ins")


# ---------------------------------------------------------------------------
# Daily Update Check
# ---------------------------------------------------------------------------
# How often to re-check while Kodi stays open (Fire TV / Google TV devices
# often run Kodi for days without a restart).
UPDATE_CHECK_INTERVAL = 24 * 3600


def is_busy_for_prompt():
    """Don't pop an update prompt over playback or another dialog."""
    return (xbmc.Player().isPlaying() or
            xbmc.getCondVisibility("System.HasModalDialog(true)") or
            os.path.exists(FIRSTRUN_FILE) or
            os.path.exists(updates.POST_UPDATE_FILE))


def move_to_replacement(old_id, new_build):
    """
    The installed build is no longer published: tells the user and starts the
    switch to the build that replaces it, keeping their settings. There is no
    "later" choice; if the download is cancelled or fails, this runs again at
    the next check. Devices used for publishing are left alone.
    """
    if updates.load_publish_token():
        xbmc.log(f"[CutCableWizard] '{old_id}' was replaced by '{new_build['id']}'; not "
                 "switching because this device has a Publishing Token.", xbmc.LOGINFO)
        return
    xbmc.log(f"[CutCableWizard] '{old_id}' was replaced by '{new_build['id']}'; switching.",
             xbmc.LOGINFO)
    note = (new_build.get('replaces_note') or '').strip()
    xbmcgui.Dialog().ok(
        "Your Build Is Changing",
        f"Your current build has been retired. This device will now switch to "
        f"[B]{new_build['name']}[/B].\n\n"
        "Your setup settings and favourites will be kept."
        + (f"\n\n{note}" if note else ""))
    xbmc.executebuiltin("RunPlugin(plugin://plugin.program.cutcablewizard/?action=update)")
    return True


def run_update_check():
    """
    Prompts the user if a newer version of their installed build is published.
    Public builds are checked against builds.json. The admin build is checked
    against its private GitHub releases, but only when an admin URL + token
    are configured on this device AND the admin build is installed.
    Runs silently on any failure.
    Returns True if an update was started.
    """
    build_id, installed_version = get_installed_info()
    if not build_id or not installed_version:
        return

    if build_id == updates.ADMIN_BUILD_ID:
        admin_url, admin_token = updates.load_admin_settings()
        if not (admin_url and admin_token):
            xbmc.log("[CutCableWizard] Update check: admin build installed but no "
                     "admin URL/token configured - skipping.", xbmc.LOGINFO)
            return
        try:
            latest = updates.find_latest_admin_release(admin_url, admin_token)
        except Exception as e:
            xbmc.log(f"[CutCableWizard] Update check: admin release lookup failed: {e}",
                     xbmc.LOGWARNING)
            return
        if not latest:
            return
        build_name     = updates.ADMIN_BUILD_NAME
        latest_version = latest['version']
        changelog      = latest.get('changelog', '')
    else:
        manifest = get_json(updates.MANIFEST_URL)
        if not manifest:
            xbmc.log("[CutCableWizard] Update check: could not reach manifest.", xbmc.LOGWARNING)
            return

        current_build, retired = updates.find_build(manifest, build_id)
        if not current_build:
            xbmc.log(f"[CutCableWizard] Update check: build '{build_id}' not found in manifest.", xbmc.LOGWARNING)
            return
        if retired:
            return move_to_replacement(build_id, current_build)
        build_name     = current_build['name']
        latest_version = current_build.get('version', '')
        changelog      = current_build.get('changelog', '')

    if not updates.is_newer(latest_version, installed_version):
        xbmc.log(f"[CutCableWizard] Update check: '{build_id}' is up to date (v{installed_version}).", xbmc.LOGINFO)
        return

    if updates.is_snoozed(build_id, latest_version):
        xbmc.log(f"[CutCableWizard] Update check: v{latest_version} available but the user "
                 "asked to be reminded later.", xbmc.LOGINFO)
        return

    xbmc.log(f"[CutCableWizard] Update available: {build_id} v{installed_version} -> v{latest_version}", xbmc.LOGINFO)

    if updates.prompt_update(build_name, installed_version, latest_version, changelog,
                             heading="Build Update Available",
                             footer="(Your setup settings will be kept.)"):
        # Goes straight to the update instead of the wizard's main menu.
        updates.clear_snooze()
        xbmc.executebuiltin("RunPlugin(plugin://plugin.program.cutcablewizard/?action=update)")
        return True
    else:
        updates.ask_snooze(build_id, latest_version)


def check_all():
    """Build update first; the Fire TV "update Kodi" notice only if none was started."""
    if not run_update_check() and updates.kodi_notice_due():
        updates.show_kodi_notice(get_json(updates.MANIFEST_URL))


# ---------------------------------------------------------------------------
# Service Entry Point
# ---------------------------------------------------------------------------
def finish_interrupted_update(monitor):
    """
    Kodi closed while an update was being applied: carries on from the journal
    (see inplace.py), then closes Kodi so it starts with the finished build.
    """
    journal = inplace.read_journal()
    if not journal:
        return
    name = f"{journal['finish']['name']} v{journal['finish']['version']}"
    attempt = journal.get('attempts', 0) + 1
    xbmc.log(f"[CutCableWizard] Finishing the interrupted update to {name} "
             f"(attempt {attempt}).", xbmc.LOGINFO)
    if attempt > inplace.MAX_ATTEMPTS:
        inplace.discard()
        xbmcgui.Dialog().ok(
            "Update Not Finished",
            f"The update to [B]{name}[/B] could not be completed on this device.\n\n"
            "Please open the CutCable Wizard and choose [B]Install Build[/B] to install it again.")
        return
    journal['attempts'] = attempt
    inplace.write_journal(journal)
    if not wait_for_menus(monitor):
        return

    dp = xbmcgui.DialogProgress()
    dp.create("Finishing Your Update", name)
    try:
        inplace.apply(journal, lambda pct, note: dp.update(pct, note))
    except Exception as e:
        dp.close()
        xbmc.log(f"[CutCableWizard] Interrupted update failed again: {e!r}", xbmc.LOGWARNING)
        xbmcgui.Dialog().ok("Update Not Finished",
                            f"The update to [B]{name}[/B] stopped: {e}\n\n"
                            "It will be tried again the next time Kodi starts.")
        return
    dp.close()
    xbmcgui.Dialog().ok(
        "Update Complete",
        f"Kodi closed during the update to [B]{name}[/B], so it has been finished now.\n\n"
        "Kodi will close once more. After you re-open it, please wait up to a minute while "
        "your settings are re-applied.")
    os._exit(1)


def run_service():
    monitor = xbmc.Monitor()
    xbmc.log("[CutCableWizard] Service started.", xbmc.LOGINFO)
    finish_interrupted_update(monitor)

    # Gaming builds: make sure IAGL's game database is unpacked (does nothing
    # once it exists, so this only ever runs once per install)
    updates.repair_iagl_db()

    # Size Kodi's video buffer for this device's RAM (once per install)
    buffer_set = updates.tune_cache()
    last_check = time.time()
    hls_done   = updates.relax_hls_check()      # Kodi 22 only (once per install)

    if os.path.exists(FIRSTRUN_FILE):
        run_first_time_setup(monitor)
    elif os.path.exists(updates.POST_UPDATE_FILE):
        apply_post_update(monitor, standalone=True)
    elif wait_for_boot(monitor):
        if buffer_set:
            updates.save_kodi_settings()
        if is_busy_for_prompt():
            last_check = 0            # something is playing: check once it's idle
        else:
            # Repairs devices that got a build made for another device type
            # (checked once per installed build).
            fix_platform_addons(monitor)
            check_all()

    # Re-check every 24h while Kodi stays open. Checks that come due during
    # playback (or while setup is running) wait for the next idle moment.
    hls_done = hls_done or updates.relax_hls_check()
    priorities_done = not pvr.is_admin_build()
    while not monitor.waitForAbort(300 if priorities_done else 60):
        if not priorities_done and not is_busy_for_prompt():
            priorities_done = pvr.keep_priorities()     # once per start
        hls_done = hls_done or updates.relax_hls_check()
        if time.time() - last_check < UPDATE_CHECK_INTERVAL:
            continue
        if is_busy_for_prompt():
            continue
        last_check = time.time()
        check_all()

    xbmc.log("[CutCableWizard] Service stopped.", xbmc.LOGINFO)


if __name__ == '__main__':
    run_service()
