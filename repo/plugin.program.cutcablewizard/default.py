import xbmc, xbmcgui, xbmcaddon, os, sys, shutil, urllib.error, json, zipfile, xbmcvfs, re
from resources.lib import updates, buildtools, binaries, transfer, inplace, pvr

# ---------------------------------------------------------------------------
# Addon Constants
# ---------------------------------------------------------------------------
ADDON    = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo('id')
HOME     = xbmcvfs.translatePath("special://home/")

FIRSTRUN_STEPS_FILE = updates.FIRSTRUN_STEPS_FILE

BUILD_NAMES = {
    'cordcutter_base':         'CordCutter Base',
    'cordcutter_plus':         'CordCutter Plus',
    'cordcutter_plus_gaming':  'CordCutter Plus w Gaming',
    'cordcutter_admin':        'CordCutter Admin',
    # No longer offered; names kept for devices that still have them installed
    'cordcutter_pro':          'CordCutter Pro',
    'cordcutter_pro_gaming':   'CordCutter Pro w Gaming',
}

HIDDEN_BUILD_IDS = {'cordcutter_fresh_start'}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
get_json           = updates.get_json
get_installed_info = updates.get_installed_info
github_api_request = updates.github_api_request


def resolve_github_release_url(url, token):
    """
    For private GitHub release download URLs, resolves the direct API download
    URL for the asset. GitHub private release assets cannot be downloaded via
    the browser URL with a token — they must go through the API.

    Parses: https://github.com/OWNER/REPO/releases/download/TAG/FILENAME
    Returns: (api_asset_url, headers, sha256_or_None) or raises an exception on failure.
    """
    m = re.match(
        r'https://github\.com/([^/]+)/([^/]+)/releases/download/([^/]+)/(.+)',
        url
    )
    if not m:
        return url, {'Authorization': f'Bearer {token}', 'User-Agent': 'Kodi-Wizard',
                     'Accept': 'application/octet-stream'}, None

    owner, repo, tag, filename = m.groups()
    xbmc.log(f"[CutCableWizard] Resolving GitHub release asset: {owner}/{repo}@{tag}/{filename}", xbmc.LOGINFO)

    api_url      = f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}"
    release_data = github_api_request(api_url, token)

    assets = release_data.get('assets', [])
    asset  = next((a for a in assets if a['name'] == filename), None)
    if not asset:
        asset_names = [a['name'] for a in assets]
        raise Exception(f"Asset '{filename}' not found in release '{tag}'.\n\n"
                        f"Available assets: {asset_names}")

    asset_api_url = f"https://api.github.com/repos/{owner}/{repo}/releases/assets/{asset['id']}"
    dl_headers    = {
        'Authorization':        f'Bearer {token}',
        'Accept':               'application/octet-stream',
        'User-Agent':           'Kodi-Wizard',
        'X-GitHub-Api-Version': '2022-11-28'
    }
    # GitHub publishes a SHA-256 for each release file ("digest": "sha256:<hex>")
    digest = str(asset.get('digest') or '')
    sha256 = digest.split(':', 1)[1].lower() if digest.lower().startswith('sha256:') else None
    xbmc.log(f"[CutCableWizard] Resolved asset ID {asset['id']} — downloading via API.", xbmc.LOGINFO)
    return asset_api_url, dl_headers, sha256


# Admin credentials live in resources/lib/updates.py so the service can use them too.
load_admin_settings = updates.load_admin_settings
save_admin_settings = updates.save_admin_settings


# ---------------------------------------------------------------------------
# Fresh Start
# ---------------------------------------------------------------------------
FRESH_START_BUILD_ID = 'cordcutter_fresh_start'


def wipe_kodi():
    for folder in ['addons', 'userdata', 'packages', 'temp', 'Database']:
        path = os.path.join(HOME, folder)
        if os.path.exists(path):
            try:
                shutil.rmtree(path, ignore_errors=True)
            except Exception:
                pass
    updates.clear_state_files()
    inplace.discard()
    try:
        os.remove(os.path.join(HOME, 'installed_version.txt'))
    except OSError:
        pass


def smart_fresh_start(manifest):
    if not xbmcgui.Dialog().yesno(
        "Fresh Start",
        "This will completely wipe your Kodi installation and restore a "
        "clean base with only the CutCableWizard installed.\n\n"
        "Are you absolutely sure?"
    ):
        return False

    if not manifest:
        xbmcgui.Dialog().ok(
            "Fresh Start Error",
            "Could not reach the build server to download the clean slate.\n\n"
            "Please check your internet connection and try again."
        )
        return False

    builds      = manifest.get('builds', [])
    fresh_build = next((b for b in builds if b['id'] == FRESH_START_BUILD_ID), None)
    if not fresh_build:
        xbmcgui.Dialog().ok(
            "Fresh Start Error",
            "The clean slate build was not found in the manifest.\n\n"
            "Please update the CutCableWizard to the latest version."
        )
        return False

    zip_path = os.path.join(HOME, "freshstart.zip")
    admin_config = None
    wiped        = False
    dp = xbmcgui.DialogProgress()
    dp.create("Fresh Start", "Downloading clean slate...")

    def dl_progress(done, total, note):
        dp.update(int(done * 100 / total) if total else 0, note or "Downloading clean slate...")
        return not dp.iscanceled()

    try:
        try:
            part, got_sha256 = transfer.download(
                fresh_build['download_url'], zip_path,
                key=f"freshstart|{fresh_build.get('version')}|{fresh_build['download_url']}",
                headers={'User-Agent': 'Kodi-Wizard'}, progress=dl_progress)
        except transfer.DownloadCancelled:
            dp.close()
            return False

        dp.update(0, "Verifying download...")
        expected = (fresh_build.get('sha256') or '').lower()
        if expected and got_sha256 != expected:
            transfer.discard(zip_path)
            raise ValueError("The download doesn't match the published checksum (SHA-256), "
                             "so it was not used. Please try again.")
        try:
            transfer.check_zip(part, checksum_verified=bool(expected))
        except zipfile.BadZipFile:
            transfer.discard(zip_path)
            raise

        dp.update(0, "Wiping Kodi...")
        # Keep admin URL / tokens on devices that have them, and never let an
        # older wizard inside the clean-slate zip replace this one.
        admin_config = updates.backup_admin_config()
        updates.stash_running_wizard()
        calibration = updates.read_calibration(stash=True)
        wiped = True
        wipe_kodi()

        while True:
            dp.update(0, "Restoring clean slate...")
            try:
                transfer.extract(part, HOME, progress=lambda i, t, n: dp.update(
                    int(i * 100 / t) if t else 0, f"Restoring: {n[:35]}"))
                break
            except transfer.ExtractError as ex:
                dp.close()
                if not xbmcgui.Dialog().yesno(
                        "Extraction Problem",
                        f"Unpacking stopped: {ex}\n\nTry again?"):
                    raise ValueError(f"Unpacking stopped: {ex}")
                dp = xbmcgui.DialogProgress()
                dp.create("Fresh Start", "Restoring clean slate...")

        updates.restore_admin_config(admin_config)
        updates.restore_newest_wizard()
        updates.tune_for_device()
        updates.restore_calibration(calibration)
        updates.reset_slyguy_device_values()

        dp.close()
        transfer.finish(zip_path)
        return True

    except Exception as e:
        dp.close()
        updates.restore_admin_config(admin_config)   # no-op if nothing was saved
        updates.restore_newest_wizard()
        xbmcgui.Dialog().ok(
            "Fresh Start Error",
            f"Fresh Start failed:\n\n{updates.CERT_ERROR_HELP if updates.is_cert_error(e) else str(e)}\n\n"
            + ("Kodi had already been cleared. Your admin settings were kept; please run "
               "Fresh Start again." if wiped else "Your existing setup has not been modified.")
        )
        return False


# ---------------------------------------------------------------------------
# Build Installation
# ---------------------------------------------------------------------------
def _folder_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def has_room_for(size_mb):
    """
    Rough check that the download (size_mb) plus the unpacked build fit,
    counting the space the current build frees when it is wiped.
    Returns (ok, free_mb, need_mb).
    """
    if not size_mb:
        return True, 0, 0
    try:
        free_mb = shutil.disk_usage(HOME).free / 1048576.0
        current = sum(_folder_size(os.path.join(HOME, d)) for d in ('addons', 'userdata')) / 1048576.0
    except Exception:
        return True, 0, 0
    need_download = size_mb + 50
    need_total    = size_mb * 2.8 + 150 - current * 0.9     # zip + ~1.8x unpacked
    need_mb       = max(need_download, need_total)
    return free_mb >= need_mb, int(free_mb), int(need_mb)


def show_installed(name, version, maintenance, updated, pending):
    if maintenance:
        done_msg = ("[B]Maintenance install:[/B] First Run Setup is skipped, so the "
                    "build is exactly as published - ready for your changes and "
                    "Package & Publish.\n\n"
                    "You can still run First Run Setup from the wizard menu.")
    elif not updated:
        done_msg = ("[B]IMPORTANT:[/B] After you re-open Kodi, First Run Setup starts by "
                    "itself, usually within a minute. Please wait for it to appear.")
    elif pending:
        done_msg = ("Your previous setup choices will be kept. This version adds "
                    "new setup steps. After you re-open Kodi, please wait up to a "
                    "minute and you will be asked only about those.")
    else:
        done_msg = ("Your previous setup choices (device name, weather, accounts, "
                    "sound, favourites etc.) will be kept - no First Run Setup needed.\n\n"
                    "After you re-open Kodi, please wait up to a minute while your "
                    "settings are re-applied.")

    xbmcgui.Dialog().ok(
        "Update Complete" if updated else "Install Complete",
        f"[B]{name} v{version}[/B] has been applied!\n\n"
        "Kodi must now FORCE CLOSE to load the new skin.\n\n" + done_msg
    )


def update_in_place(url, name, version, build_id, firstrun_steps, extra_headers, carried, pending):
    """
    Updates the installed build by replacing only what changed. Returns False
    if a full install should be done instead; nothing has been changed then.
    """
    dp = xbmcgui.DialogProgress()
    dp.create("CordCutter Wizard", f"Checking what has changed in {name}...")

    def progress(pct, note):
        dp.update(pct, note)
        return not dp.iscanceled()

    try:
        headers = {'User-Agent': 'Kodi-Wizard', 'Accept': 'application/octet-stream'}
        headers.update(extra_headers or {})
        token = headers.get('Authorization', '').replace('Bearer ', '')
        if token and '/releases/download/' in url:
            url, headers, _sha256 = resolve_github_release_url(url, token)
        keep_state = updates.snapshot_user_settings(carried, build_id, copy=False)
        plan = inplace.prepare(url, headers, keep_state['paths'], progress)
        plan['attempts'] = 0
        plan['finish'] = {
            'build_id': build_id, 'version': version, 'name': name, 'keep_state': keep_state,
            'carried': carried, 'pending': pending, 'firstrun_steps': firstrun_steps,
            'favourites': updates.read_favourites(), 'calibration': updates.read_calibration()}
        inplace.write_journal(plan)
    except transfer.DownloadCancelled:
        dp.close()
        inplace.discard()
        binaries.cleanup()
        return True
    except inplace.NotPossible as e:
        dp.close()
        inplace.discard()
        binaries.cleanup()
        xbmc.log(f"[CutCableWizard] Can't update in place ({e}); using the full install.",
                 xbmc.LOGWARNING)
        return False
    except Exception as e:
        dp.close()
        inplace.discard()
        binaries.cleanup()
        xbmc.log(f"[CutCableWizard] Update could not be prepared: {e!r}", xbmc.LOGWARNING)
        xbmcgui.Dialog().ok(
            "Update Not Installed",
            f"{updates.CERT_ERROR_HELP if updates.is_cert_error(e) else e}\n\n"
            "Your existing setup has not been modified.")
        return True

    # From here the journal is on disk: if Kodi closes, the service finishes it.
    while True:
        try:
            inplace.apply(plan, lambda pct, note: dp.update(pct, note))
            break
        except Exception as e:
            dp.close()
            xbmc.log(f"[CutCableWizard] Update stopped: {e!r}", xbmc.LOGWARNING)
            if not xbmcgui.Dialog().yesno(
                    "Update Interrupted",
                    f"The update stopped: {e}\n\nTry again now? If you choose No, it continues "
                    "the next time Kodi starts."):
                return True
            dp = xbmcgui.DialogProgress()
            dp.create("CordCutter Wizard", "Updating files...")
    dp.close()
    show_installed(name, version, False, True, pending)
    os._exit(1)


def install_build(url, name, version, build_id,
                  firstrun_steps=None, extra_headers=None, sha256=None, size_mb=0,
                  maintenance=False, replaces=(), in_place=False):
    """
    in_place: when updating, download and replace only the files that differ
    instead of wiping Kodi (see inplace.py). Falls back to the full install
    if the build can't be updated that way.

    replaces: ids of retired builds this one takes over from. Coming from one
    of those counts as an update, so the user's settings are kept.

    maintenance=True (publishing devices only): installs the build exactly as
    published - no First Run Setup and no carrying over of the previous
    build's settings - ready to be changed and re-published.
    """
    zip_path = os.path.join(HOME, "build.zip")
    expected_sha256 = (sha256 or '').lower() or None

    installed_id, installed_version = get_installed_info()

    # Same build (or the retired one it replaces), first run already finished
    # -> this is an update. Carry the user's First Run choices over instead of
    # asking them all again.
    is_update = (not maintenance
                 and (installed_id == build_id or installed_id in (replaces or ()))
                 and not os.path.exists(updates.FIRSTRUN_FILE))
    carried, pending = ([], firstrun_steps)
    if is_update:
        carried, pending = updates.plan_same_build_update(installed_id, firstrun_steps)

    if installed_id and installed_id != build_id and not is_update:
        installed_name = BUILD_NAMES.get(installed_id, installed_id)
        if not xbmcgui.Dialog().yesno(
            "Replace Existing Build?",
            f"You currently have [B]{installed_name} v{installed_version}[/B] installed.\n\n"
            f"Installing [B]{name} v{version}[/B] will completely replace it and "
            f"wipe your current setup.\n\n"
            "Are you sure you want to continue?"
        ):
            return

    if in_place and is_update and update_in_place(
            url, name, version, build_id, firstrun_steps, extra_headers, carried, pending):
        return

    ok, free_mb, need_mb = has_room_for(size_mb)
    if not ok and not xbmcgui.Dialog().yesno(
        "Low Storage",
        f"[B]{name}[/B] needs about {need_mb} MB free to download and install, and this "
        f"device has {free_mb} MB free.\n\n"
        "Clearing space first is recommended (e.g. uninstall unused apps, or clear "
        "Kodi's cache with EZ Maintenance+). Try anyway?"
    ):
        return

    admin_config = None
    wiped        = False
    saved_favourites = None
    dp = xbmcgui.DialogProgress()
    dp.create("CordCutter Wizard", f"Downloading {name}...")

    def dl_progress(done, total, note):
        if note:
            dp.update(int(done * 100 / total) if total else 0, note)
        elif total:
            dp.update(int(done * 100 / total),
                      f"Downloading {name}...  {done // 1048576} of {total // 1048576} MB")
        return not dp.iscanceled()

    try:
        headers = {'User-Agent': 'Kodi-Wizard', 'Accept': 'application/octet-stream'}
        if extra_headers:
            headers.update(extra_headers)

        # Private GitHub release assets must be downloaded via the API rather
        # than the browser download URL — resolve to the API endpoint first.
        download_url = url
        bearer_token = (extra_headers or {}).get('Authorization', '').replace('Bearer ', '')
        if bearer_token and 'github.com' in url and '/releases/download/' in url:
            try:
                download_url, headers, asset_sha256 = resolve_github_release_url(url, bearer_token)
                expected_sha256 = expected_sha256 or asset_sha256
            except Exception as resolve_err:
                dp.close()
                xbmcgui.Dialog().ok(
                    "Download Error",
                    f"Could not locate the admin build asset.\n\n"
                    f"{updates.CERT_ERROR_HELP if updates.is_cert_error(resolve_err) else str(resolve_err)}"
                )
                return

        # Resumes after a dropped connection; keeps the file if the install
        # fails later so running it again doesn't download everything again.
        xbmc.log(f"[CutCableWizard] Downloading: {download_url[:80]}", xbmc.LOGINFO)
        try:
            zip_path, got_sha256 = transfer.download(
                download_url, zip_path, key=f"{build_id}|{version}|{url}",
                headers=headers, progress=dl_progress)
        except transfer.DownloadCancelled:
            dp.close()
            return
        except urllib.error.HTTPError as http_err:
            dp.close()
            xbmc.log(f"[CutCableWizard] Download HTTP {http_err.code}: {url}", xbmc.LOGWARNING)
            xbmcgui.Dialog().ok(
                "Download Error",
                f"Could not download [B]{name}[/B].\n\n"
                f"HTTP Error {http_err.code}: {http_err.reason}\n\n"
                "For the Admin build verify:\n"
                "  - The Build URL is correct\n"
                "  - The Access Token has [B]Contents: Read[/B] permission\n"
                "  - The token has not expired"
            )
            return

        dp.update(0, "Verifying download...")
        if expected_sha256:
            if got_sha256 != expected_sha256:
                transfer.discard(os.path.join(HOME, "build.zip"))
                raise ValueError("The download doesn't match the published checksum (SHA-256), "
                                 "so it was not installed. Please try again.")
            xbmc.log(f"[CutCableWizard] {name} v{version}: SHA-256 verified.", xbmc.LOGINFO)
        else:
            xbmc.log(f"[CutCableWizard] {name} v{version}: no published SHA-256; "
                     "relying on zip CRC check.", xbmc.LOGINFO)
        try:
            transfer.check_zip(zip_path, checksum_verified=bool(expected_sha256))
        except zipfile.BadZipFile:
            transfer.discard(os.path.join(HOME, "build.zip"))
            raise

        # Different kind of device than the Fire TV the build was made on?
        # Fetch the right Live TV / InputStream add-ons now, before wiping.
        dp.update(0, "Checking this device...")
        replacements, _ = binaries.prepare(zip_path, progress=lambda p, m: dp.update(p, m))
        skip_prefixes = tuple(f"addons/{a}/" for a in replacements)

        dp.update(0, "Preparing for installation...")
        admin_config = updates.backup_admin_config()
        updates.stash_running_wizard()
        keep_state   = None
        # The user's favourites aren't part of any build; keep them
        # (not for maintenance installs, which match the published build).
        saved_favourites = None if maintenance else updates.read_favourites()
        if is_update:
            dp.update(0, "Saving your current setup settings...")
            keep_state = updates.snapshot_user_settings(carried, build_id)
        calibration = updates.read_calibration(stash=True)
        wiped = True
        wipe_kodi()

        # Unpack; on a problem, offer to retry from the file already downloaded
        while True:
            dp.update(0, "Extracting build files...")
            try:
                transfer.extract(zip_path, HOME, skip_prefixes, progress=lambda i, t, n: dp.update(
                    int(i * 100 / t) if t else 0, f"Extracting: {n[:35]}"))
                break
            except transfer.ExtractError as ex:
                xbmc.log(f"[CutCableWizard] Extraction failed: {ex}", xbmc.LOGWARNING)
                dp.close()
                if not xbmcgui.Dialog().yesno(
                        "Extraction Problem",
                        f"Unpacking stopped: {ex}\n\n"
                        "Try again? (The download is kept, so nothing is downloaded again.)"):
                    raise ValueError(f"Unpacking stopped: {ex}")
                dp = xbmcgui.DialogProgress()
                dp.create("CordCutter Wizard", "Extracting build files...")

        if replacements:
            dp.update(100, "Installing add-ons for this device...")
            binaries.install(replacements)

        # Admin URL/token live under userdata, which wipe_kodi() removes.
        updates.restore_admin_config(admin_config)
        # Don't let an older wizard bundled in the build replace this one.
        updates.restore_newest_wizard()
        if keep_state is not None:
            dp.update(0, "Restoring your setup settings...")
            updates.restore_user_files(keep_state)
        updates.finish_install(build_id, version, name, keep_state, carried, pending,
                               firstrun_steps, saved_favourites, maintenance,
                               progress=lambda m: dp.update(100, m), calibration=calibration)

        dp.close()
        transfer.finish(os.path.join(HOME, "build.zip"))

        show_installed(name, version, maintenance, keep_state is not None, pending)
        os._exit(1)

    except Exception as e:
        dp.close()
        # The downloaded file is kept (unless it was bad) so a retry is quick.
        updates.restore_admin_config(admin_config)   # no-op if nothing was saved
        updates.restore_newest_wizard()
        if wiped and saved_favourites:               # so a retry keeps them too
            try:
                updates.restore_favourites(saved_favourites)
            except Exception:
                pass
        binaries.cleanup()
        xbmcgui.Dialog().ok(
            "Installation Error",
            f"Installation failed:\n\n{updates.CERT_ERROR_HELP if updates.is_cert_error(e) else str(e)}\n\n"
            + ("The previous setup had already been removed. Your admin settings were kept; "
               "please run the install again." if wiped else
               "Your existing setup has not been modified.")
        )


# ---------------------------------------------------------------------------
# Re-run First Run Setup
# ---------------------------------------------------------------------------
def trigger_first_run_setup(manifest):
    build_id, version = get_installed_info()
    if not build_id:
        xbmcgui.Dialog().ok(
            "First Run Setup",
            "No build is currently installed.\n\n"
            "Please install a build first before running setup."
        )
        return

    firstrun_steps = None
    if manifest:
        current_build, _retired = updates.find_build(manifest, build_id)
        if current_build:
            firstrun_steps = current_build.get('firstrun_steps')

    if build_id == 'cordcutter_admin' and not firstrun_steps:
        firstrun_steps = list(updates.ADMIN_DEFAULT_STEPS)

    build_name = BUILD_NAMES.get(build_id, build_id)
    if not xbmcgui.Dialog().yesno(
        "Re-run First Run Setup",
        f"This will restart Kodi and run the First Run Setup wizard for "
        f"[B]{build_name}[/B].\n\n"
        "Any settings previously configured during setup can be updated.\n\n"
        "Are you sure you want to continue?"
    ):
        return

    for addon_id in ['plugin.program.iptv.merge']:
        xbmc.executeJSONRPC(json.dumps({
            "jsonrpc": "2.0",
            "method": "Addons.SetAddonEnabled",
            "params": {"addonid": addon_id, "enabled": False},
            "id": 1
        }))
        xbmc.log(f"[CutCableWizard] Pre-setup: disabled {addon_id}", xbmc.LOGINFO)

    try:
        with open(os.path.join(HOME, 'firstrun.txt'), 'w') as f:
            f.write("pending")
        if firstrun_steps:
            with open(FIRSTRUN_STEPS_FILE, 'w') as f:
                f.write(','.join(firstrun_steps))
        elif os.path.exists(FIRSTRUN_STEPS_FILE):
            os.remove(FIRSTRUN_STEPS_FILE)
    except Exception as e:
        xbmcgui.Dialog().ok("Error", f"Could not write setup trigger files:\n\n{str(e)}")
        return

    xbmcgui.Dialog().ok(
        "First Run Setup Scheduled",
        "Setup has been scheduled.\n\n"
        "Kodi will now close. After you reopen it, First Run Setup starts by "
        "itself, usually within a minute."
    )
    os._exit(1)


# ---------------------------------------------------------------------------
# Admin Settings
# ---------------------------------------------------------------------------
def _mask(token):
    return f"****{token[-4:]}" if token and len(token) > 8 else ("Set" if token else "Not set")


def _input_token(heading):
    """Hidden input. Returns '' if left blank or cancelled."""
    return xbmcgui.Dialog().input(heading, option=xbmcgui.ALPHANUM_HIDE_INPUT).strip()


def configure_admin_settings():
    """Admin build URL + read token. Blank/Back keeps the current value."""
    data          = updates._read_config()
    current_url   = (data.get('admin_build_url') or '').strip()
    current_token = (data.get('admin_token') or '').strip()
    dialog        = xbmcgui.Dialog()

    choice = dialog.select("Admin Build Access", [
        f"Build URL: {current_url or 'Not set'}",
        f"Access Token: {_mask(current_token)}",
        "Clear URL and Token from this device",
    ])
    if choice == 0:
        url = dialog.input("Admin Build URL (leave blank to keep current)",
                           defaultt=current_url).strip()
        if url and url != current_url:
            updates.save_admin_settings(url, current_token)
            dialog.ok("Admin Settings Saved", "Build URL saved.")
    elif choice == 1:
        token = _input_token("Access Token (hidden - leave blank to keep current)")
        if token:
            updates.save_admin_settings(current_url, token)
            dialog.ok("Admin Settings Saved",
                      "Access Token saved." + ("" if current_url else
                      "\n\nAdd the Build URL too for the Admin build to appear."))
    elif choice == 2:
        if dialog.yesno("Clear Admin Access",
                        "Remove the Admin Build URL and Access Token from this device?"):
            updates.save_admin_settings('', '')
            dialog.ok("Admin Settings", "Admin URL and Token removed.")


def configure_publish_token():
    """Write-capable token used only by Package & Publish."""
    dialog  = xbmcgui.Dialog()
    current = updates.load_publish_token()
    choice  = dialog.select(f"Publishing Token: {_mask(current)}", [
        "Set / replace Publishing Token",
        "Remove Publishing Token from this device",
        "What permissions does it need?",
    ])
    if choice == 0:
        token = _input_token("Publishing Token (hidden)")
        if token:
            updates.set_config_value('publish_token', token)
            dialog.ok("Publishing Token", "Saved on this device only. It is never included in any build.")
    elif choice == 1:
        if dialog.yesno("Publishing Token", "Remove the Publishing Token from this device?"):
            updates.set_config_value('publish_token', None)
            dialog.ok("Publishing Token", "Removed.")
    elif choice == 2:
        dialog.textviewer("Publishing Token", (
            "Create a fine-grained personal access token on GitHub:\n"
            "Settings > Developer settings > Fine-grained tokens > Generate new token\n\n"
            "Repository access: Only select repositories\n"
            "  - repository.cutcablewizard\n"
            "  - your private admin build repository\n\n"
            "Permissions: Contents = Read and write (nothing else)\n"
            "Expiration: set one (e.g. 90 days) and replace it when it expires.\n\n"
            "Only add it on the device(s) you build on. It is stored in the wizard's "
            "settings file on this device, is never put in a build, and is kept through build installs and Fresh Start. Use Remove above to take it off a device."))


def admin_menu(manifest):
    admin_url, admin_token = load_admin_settings()
    publish_token          = updates.load_publish_token()
    options = [("Admin Build Access (URL & Token)", configure_admin_settings),
               (f"Publishing Token  [{_mask(publish_token)}]", configure_publish_token)]
    # Build packaging only on devices already set up for the admin build
    if admin_url and admin_token:
        options.append(("Package & Publish Build",
                        lambda: buildtools.package_and_publish(manifest)))
    if pvr.is_admin_build():
        options.append(("Live TV Client Priorities", pvr.menu))
    choice = xbmcgui.Dialog().select("Admin Settings", [o[0] for o in options])
    if choice >= 0:
        options[choice][1]()


# ---------------------------------------------------------------------------
# Update Check
# ---------------------------------------------------------------------------
def find_available_update(manifest):
    """
    Returns (build_dict, installed_version, extra_headers) when a newer version
    of the installed build is published, or when the installed build has been
    retired in favour of another one. Otherwise None.

    The admin build is only checked when an admin URL + token are configured
    and the admin build is the one installed.
    """
    build_id, installed_version = get_installed_info()
    if not build_id or not installed_version:
        return None

    if build_id == updates.ADMIN_BUILD_ID:
        admin_build, admin_token = updates.get_admin_build(manifest)
        if not admin_build or not admin_build.get('version_known'):
            return None
        if updates.is_newer(admin_build['version'], installed_version):
            return admin_build, installed_version, {'Authorization': f'Bearer {admin_token}'}
        return None

    if not manifest:
        return None
    current_build, retired = updates.find_build(manifest, build_id)
    if not current_build:
        return None
    if retired or updates.is_newer(current_build.get('version', ''), installed_version):
        return current_build, installed_version, None
    return None


def install_available_update(manifest):
    """
    Installs the newest version of the installed build. Only used after the
    user accepts the startup service's "Update Available" prompt, which is the
    one place that offers updates (the menu heading also shows them).
    """
    found = find_available_update(manifest)
    if not found:
        xbmcgui.Dialog().ok("No Update Available",
                            "Your build is already up to date.")
        return

    build, _installed_version, extra_headers = found
    install_build(
        url            = build['download_url'],
        name           = build['name'],
        version        = build['version'],
        build_id       = build['id'],
        firstrun_steps = build.get('firstrun_steps'),
        extra_headers  = extra_headers,
        sha256         = build.get('sha256'),
        size_mb        = build.get('size_mb', 0),
        replaces       = build.get('replaces'),
        # "full_updates": true in builds.json goes back to full installs
        in_place       = not build.get('full_updates')
    )


# ---------------------------------------------------------------------------
# Main Menu
# ---------------------------------------------------------------------------
def installed_build_status(manifest, admin_build=None):
    """
    One-line status for the main menu heading, e.g.
      Installed: CordCutter Plus v1.2.0
      Installed: CordCutter Plus v1.1.0  (v1.2.0 available)
      No build installed
    Uses data already fetched for the menu, so it adds no extra network calls.
    """
    build_id, version = get_installed_info()
    if not build_id:
        return "No build installed"

    latest = None
    if build_id == updates.ADMIN_BUILD_ID:
        name = updates.ADMIN_BUILD_NAME
        if admin_build and admin_build.get('version_known'):
            latest = admin_build['version']
    else:
        entry, retired = updates.find_build(manifest, build_id)
        if retired:
            return (f"Installed: {BUILD_NAMES.get(build_id, build_id)} v{version}"
                    f"  [COLOR yellow](replaced by {entry['name']})[/COLOR]")
        name   = entry['name'] if entry else BUILD_NAMES.get(build_id, build_id)
        latest = entry.get('version') if entry else None

    status = f"Installed: {name} v{version}"
    if latest and updates.is_newer(latest, version):
        status += f"  [COLOR yellow](v{latest} available)[/COLOR]"
    return status


def main_menu():
    manifest = get_json(updates.MANIFEST_URL)

    # Launched from the service's "Update Available" prompt:
    # plugin://plugin.program.cutcablewizard/?action=update
    if 'action=update' in ' '.join(sys.argv[1:]):
        install_available_update(manifest)
        return

    # The admin build needs its own GitHub lookup. Only do it before showing the
    # menu when the heading needs it; otherwise it waits for "Install Build".
    admin_build = admin_token = None
    if get_installed_info()[0] == updates.ADMIN_BUILD_ID:
        admin_build, admin_token = updates.get_admin_build(manifest)

    options = ["Install Build", "Fresh Start", "First Run Setup", "Admin Settings"]
    choice  = xbmcgui.Dialog().select(
        f"CutCable Wizard v{ADDON.getAddonInfo('version')}  -  "
        f"{installed_build_status(manifest, admin_build)}", options)

    if choice == 0:
        if not admin_build and load_admin_settings()[0]:
            dp = xbmcgui.DialogProgress()
            dp.create("CutCable Wizard", "Checking for the latest builds...")
            try:
                admin_build, admin_token = updates.get_admin_build(manifest)
            finally:
                dp.close()

        if not manifest and not admin_build:
            xbmcgui.Dialog().ok(
                "Error",
                "Could not reach the build server.\n"
                "Please check your internet connection."
            )
            return

        builds = []
        if manifest:
            builds = [b for b in manifest.get('builds', [])
                      if b['id'] not in HIDDEN_BUILD_IDS
                      and not b.get('admin_only', False)
                      # Xbox Kodi has no emulator add-ons, so games can't launch
                      and not (updates.is_xbox() and updates.is_gaming_build(b))]

        if admin_build:
            builds.append(admin_build)

        items = []
        for b in builds:
            size_mb  = b.get('size_mb', 0)
            size_str = f"{size_mb} MB" if size_mb else "N/A"
            item = xbmcgui.ListItem(
                label  = f"{b['name']}  |  v{b['version']}  |  {size_str}",
                label2 = b.get('description', '')
            )
            items.append(item)

        sel = xbmcgui.Dialog().select("CutCable Wizard", items, useDetails=True)
        maintenance = in_place = False
        ram = updates.device_ram_mb()
        if (sel != -1 and updates.is_gaming_build(builds[sel])
                and ram and ram < updates.GAMING_RAM_MB
                and not xbmcgui.Dialog().yesno(
                    "Not Enough Memory For Games",
                    f"[B]{builds[sel]['name']}[/B] needs a device with at least 2 GB of memory. "
                    f"This one has about {ram / 1024:.1f} GB, so games may crash or not start.\n\n"
                    "The same build without gaming is recommended. Install anyway?")):
            sel = -1
        if sel != -1 and updates.load_publish_token():
            # Publishing devices: optionally install the build as-is for editing
            modes = ["Normal install (with First Run Setup)",
                     "Build maintenance - skip First Run Setup (for editing & publishing)"]
            if get_installed_info()[0] in [builds[sel]['id'], *(builds[sel].get('replaces') or [])]:
                modes.append("Update - replace only changed files (what users get)")
            mode = xbmcgui.Dialog().select("How should this build be installed?", modes)
            if mode < 0:
                sel = -1
            maintenance = (mode == 1)
            in_place    = (mode == 2)
        if sel != -1:
            selected       = builds[sel]
            is_admin_build = selected['id'] == updates.ADMIN_BUILD_ID
            install_build(
                url            = selected['download_url'],
                name           = selected['name'],
                version        = selected['version'],
                build_id       = selected['id'],
                firstrun_steps = selected.get('firstrun_steps'),
                extra_headers  = {'Authorization': f'Bearer {admin_token}'}
                                 if is_admin_build else None,
                sha256         = selected.get('sha256'),
                size_mb        = selected.get('size_mb', 0),
                maintenance    = maintenance,
                replaces       = selected.get('replaces'),
                in_place       = in_place
            )

    elif choice == 1:
        if smart_fresh_start(manifest):
            xbmcgui.Dialog().ok(
                "Fresh Start Complete",
                "Kodi has been wiped and restored to a clean slate.\n\n"
                "Unknown Sources are enabled and the CutCableWizard is ready.\n\n"
                "Kodi will now close. Reopen it when you are ready to install a build."
            )
            os._exit(1)

    elif choice == 2:
        trigger_first_run_setup(manifest)

    elif choice == 3:
        admin_menu(manifest)


if __name__ == '__main__':
    main_menu()
