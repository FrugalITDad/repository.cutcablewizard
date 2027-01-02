"""
Shared update helpers for CutCableWizard (used by default.py and service.py).

Covers:
  - Version comparison (only prompt when the published version is NEWER)
  - Admin build credentials (admin_config.json) and admin release lookup
  - Carrying First Run Setup choices across a same-build update
"""
import os, re, json, ssl, shutil, time, zipfile, urllib.request
import xml.etree.ElementTree as ET
import xbmc, xbmcgui, xbmcvfs, xbmcaddon

ADDON_ID      = 'plugin.program.cutcablewizard'
HOME          = xbmcvfs.translatePath("special://home/")
ADDON_PROFILE = xbmcvfs.translatePath(xbmcaddon.Addon(ADDON_ID).getAddonInfo('profile'))

MANIFEST_URL  = ("https://raw.githubusercontent.com/FrugalITDad/"
                 "repository.cutcablewizard/main/builds.json")

ADMIN_BUILD_ID      = 'cordcutter_admin'
ADMIN_BUILD_NAME    = 'CordCutter Admin'
ADMIN_DEFAULT_STEPS = ['audio', 'device_name', 'iptv_sync', 'reauthorize']
ADMIN_CONFIG_FILE   = os.path.join(ADDON_PROFILE, 'admin_config.json')
# admin_config.json relative to HOME, so it can be carried through a wipe
ADMIN_CONFIG_REL    = os.path.join('userdata', 'addon_data', ADDON_ID, 'admin_config.json')

FIRSTRUN_FILE       = os.path.join(HOME, 'firstrun.txt')
FIRSTRUN_STEPS_FILE = os.path.join(HOME, 'firstrun_steps.txt')
FIRSTRUN_DONE_FILE  = os.path.join(HOME, 'firstrun_completed.json')
POST_UPDATE_FILE    = os.path.join(HOME, 'post_update.json')
RESTORE_DIR         = os.path.join(HOME, 'cutcable_restore')
SNOOZE_FILE         = os.path.join(HOME, 'update_snooze.json')
FAVOURITES_REL      = 'userdata/favourites.xml'
FAVOURITES_FILE     = os.path.join(HOME, 'userdata', 'favourites.xml')

# Notes the wizard keeps about the installed build; cleared by every install
STATE_FILES = ['firstrun.txt', 'firstrun_steps.txt', 'last_update_check.txt',
               'post_fresh_start.txt', 'firstrun_completed.json', 'post_update.json',
               'update_snooze.json', 'cache_tuned.json', 'platform_checked.json',
               'hls_check_set.json',
               'iptv_sync_attempts.txt']

# Canonical order of First Run steps (must match service.run_first_time_setup)
# ('buffer' was retired in 2.11: on Kodi 21 the video buffer is set
#  automatically by tune_cache(); builds that still list it are ignored.)
ALL_STEPS = ['subtitles', 'audio', 'weather', 'device_name', 'iagl', 'iptv_sync', 'reauthorize']

# Not part of First Run Setup, but someone may have turned these on and signed
# in by hand. If enabled, their login and enabled state survive an update of a
# public build.
OPTIONAL_ACCOUNT_ADDONS = ['script.simkl', 'plugin.video.jellycon']

# Kodi audio settings the 'audio' step changes. Order matters when they are
# re-applied: Kodi only shows (and so only accepts) the passthrough options
# once the channel layout and "Allow passthrough" are set.
AUDIO_SETTINGS = ['audiooutput.channels', 'audiooutput.passthrough',
                  'audiooutput.ac3passthrough', 'audiooutput.ac3transcode',
                  'audiooutput.eac3passthrough', 'audiooutput.dtspassthrough',
                  'audiooutput.truehdpassthrough', 'audiooutput.dtshdpassthrough']

# What each First Run step changes, so it can be captured before an update
# wipes Kodi and put back afterwards.
#   settings -> Kodi settings re-applied via JSON-RPC on next boot
#   addons   -> addon enabled/disabled state re-applied on next boot
#   paths    -> files/folders (relative to HOME) copied back over the new build
STEP_PRESERVE = {
    'subtitles':   {'settings': ['locale.subtitlelanguage']},
    'audio':       {'settings': AUDIO_SETTINGS},
    'device_name': {'settings': ['services.devicename']},
    'weather':     {'paths': ['userdata/addon_data/weather.multi']},
    'iagl':        {'paths': ['userdata/addon_data/plugin.program.iagl']},
    # iptv_sync has nothing to capture; it is simply re-run after the update.
    # reauthorize neither: ReAuthorize keeps its own backup outside the build.
}


def log(msg, level=xbmc.LOGINFO):
    xbmc.log(f"[CutCableWizard] {msg}", level)


# ---------------------------------------------------------------------------
# Versions
# ---------------------------------------------------------------------------
def _version_tuple(v):
    return tuple(int(p) for p in re.findall(r'\d+', str(v or '')))


def is_newer(latest, installed):
    """True when `latest` is a higher version than `installed`."""
    if not latest:
        return False
    if not installed:
        return True
    lt, it = _version_tuple(latest), _version_tuple(installed)
    if lt and it:
        n  = max(len(lt), len(it))
        lt = lt + (0,) * (n - len(lt))
        it = it + (0,) * (n - len(it))
        return lt > it
    return str(latest).strip() != str(installed).strip()


# ---------------------------------------------------------------------------
# Installed build info
# ---------------------------------------------------------------------------
def get_installed_info():
    path = os.path.join(HOME, 'installed_version.txt')
    if not os.path.exists(path):
        return None, None
    try:
        with open(path, 'r') as f:
            data = f.read().strip()
        if '|' in data:
            build_id, version = data.split('|', 1)
            return build_id.strip(), version.strip()
        return None, data.strip()
    except Exception:
        return None, None


def find_build(manifest, build_id):
    """
    Returns (build, retired). A build that is no longer published can be named
    in the "replaces" list of another build in builds.json; that build is then
    returned with retired=True. (None, False) if neither exists.
    """
    builds = (manifest or {}).get('builds', [])
    for b in builds:
        if b.get('id') == build_id:
            return b, False
    for b in builds:
        if build_id and build_id in (b.get('replaces') or []):
            return b, True
    return None, False


# ---------------------------------------------------------------------------
# Admin credentials
# ---------------------------------------------------------------------------
def load_admin_settings():
    """Returns (url, token) if both are set in admin_config.json, else (None, None)."""
    if not os.path.exists(ADMIN_CONFIG_FILE):
        return None, None
    try:
        with open(ADMIN_CONFIG_FILE, 'r') as f:
            data = json.load(f)
        url   = data.get('admin_build_url', '').strip()
        token = data.get('admin_token', '').strip()
        if url and token:
            return url, token
    except Exception:
        pass
    return None, None


def _read_config():
    try:
        with open(ADMIN_CONFIG_FILE, 'r') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_config(data):
    os.makedirs(ADDON_PROFILE, exist_ok=True)
    tmp = ADMIN_CONFIG_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f)
    os.replace(tmp, ADMIN_CONFIG_FILE)
    try:
        os.chmod(ADMIN_CONFIG_FILE, 0o600)
    except Exception:
        pass


def save_admin_settings(url, token):
    """Saves the admin URL/token, keeping any other saved values (publishing token etc.)."""
    try:
        data = _read_config()
        data['admin_build_url'] = url
        data['admin_token']     = token
        _write_config(data)
        return True
    except Exception as e:
        log(f"Failed to save admin settings: {e}", xbmc.LOGWARNING)
        return False


def get_config_value(key, default=None):
    return _read_config().get(key, default)


def set_config_value(key, value):
    """Sets (or with value=None removes) one value in admin_config.json."""
    try:
        data = _read_config()
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
        _write_config(data)
        return True
    except Exception as e:
        log(f"Failed to save setting {key}: {e}", xbmc.LOGWARNING)
        return False


def load_publish_token():
    return (get_config_value('publish_token') or '').strip() or None


def backup_admin_config():
    """Reads admin_config.json into memory so it survives wipe_kodi()."""
    try:
        if os.path.exists(ADMIN_CONFIG_FILE):
            with open(ADMIN_CONFIG_FILE, 'rb') as f:
                return f.read()
    except Exception:
        pass
    return None


def restore_admin_config(data):
    if not data:
        return
    try:
        os.makedirs(ADDON_PROFILE, exist_ok=True)
        with open(ADMIN_CONFIG_FILE, 'wb') as f:
            f.write(data)
    except Exception as e:
        log(f"Could not restore admin_config.json: {e}", xbmc.LOGWARNING)


# ---------------------------------------------------------------------------
# GitHub (admin build lookup)
# ---------------------------------------------------------------------------
_RELEASE_URL_RE = re.compile(
    r'https://github\.com/([^/]+)/([^/]+)/releases/download/([^/]+)/([^/?#]+)')
_ASSET_VER_RE   = re.compile(r'^(.*?)[-_]?v?(\d+(?:\.\d+)+)\.zip$', re.I)


_SSL_CTX = None


def ssl_context():
    """
    Verified TLS context. Uses the system store plus Kodi's bundled CA file
    (Android/Fire TV Python has no system store of its own) and certifi if
    present. Certificates are always checked; there is no unverified fallback.
    """
    global _SSL_CTX
    if _SSL_CTX is None:
        ctx = ssl.create_default_context()
        candidates = [os.environ.get('SSL_CERT_FILE', ''),
                      xbmcvfs.translatePath('special://xbmc/system/certs/cacert.pem')]
        try:
            import certifi
            candidates.append(certifi.where())
        except Exception:
            pass
        for path in candidates:
            if path and os.path.exists(path):
                try:
                    ctx.load_verify_locations(path)
                except Exception:
                    pass
        _SSL_CTX = ctx
    return _SSL_CTX


def is_cert_error(err):
    """True if an exception is a certificate/TLS verification failure."""
    reason = getattr(err, 'reason', err)
    return isinstance(reason, ssl.SSLError) or isinstance(err, ssl.SSLError)


CERT_ERROR_HELP = ("The secure connection to GitHub could not be verified, so nothing "
                   "was downloaded.\n\nThis is usually caused by the device's date and "
                   "time being wrong. Check Settings > Date & Time and try again.")


def make_request(url, headers=None, **kwargs):
    """
    urllib Request whose Authorization header is sent ONLY to the host in
    `url`. By default urllib copies it onto redirects (e.g. from GitHub to its
    file-storage host), which would hand the token to a second server.
    """
    headers = dict(headers or {})
    auth = headers.pop('Authorization', None)
    req = urllib.request.Request(url, headers=headers, **kwargs)
    if auth:
        req.add_unredirected_header('Authorization', auth)
    return req


def get_json(url):
    """Downloads and parses a public JSON file. Returns None on any failure."""
    try:
        req = make_request(url, {'User-Agent': 'Kodi-Wizard'})
        with urllib.request.urlopen(req, context=ssl_context(), timeout=15) as r:
            return json.loads(r.read().decode('utf-8'))
    except Exception as e:
        if is_cert_error(e):
            log(f"Certificate check failed for {url}: {e}", xbmc.LOGWARNING)
        return None


def github_api_request(api_url, token):
    context = ssl_context()
    headers = {
        'Authorization':        f'Bearer {token}',
        'Accept':               'application/vnd.github+json',
        'User-Agent':           'Kodi-Wizard',
        'X-GitHub-Api-Version': '2022-11-28'
    }
    req = make_request(api_url, headers)
    with urllib.request.urlopen(req, context=context, timeout=15) as r:
        return json.loads(r.read().decode('utf-8'))


def _asset_key(filename):
    """
    Splits a zip name into (prefix, version).
      cordcutter_admin-build-1.2.0.zip -> ('cordcutter_admin-build', '1.2.0')
      cordcutter_admin.zip             -> ('cordcutter_admin', None)
    """
    m = _ASSET_VER_RE.match(filename)
    if m:
        return m.group(1).lower(), m.group(2)
    base = filename[:-4] if filename.lower().endswith('.zip') else filename
    return base.lower(), None


def find_latest_admin_release(admin_url, token):
    """
    Looks through the releases of the repo named in the configured admin URL
    and returns the newest zip whose name matches the configured file name
    (ignoring the version number). Version comes from the file name, or from
    the release tag when the file name has no version in it.

    Returns {'version', 'download_url', 'size_mb', 'tag'} or None.
    """
    m = _RELEASE_URL_RE.match(admin_url or '')
    if not m:
        log("Admin URL is not a GitHub release download URL; cannot check for updates.",
            xbmc.LOGWARNING)
        return None
    owner, repo, _tag, filename = m.groups()
    prefix, _ = _asset_key(filename)

    releases = github_api_request(
        f"https://api.github.com/repos/{owner}/{repo}/releases?per_page=30", token)

    best = None
    for rel in releases or []:
        if rel.get('draft'):
            continue
        for a in rel.get('assets', []):
            name = a.get('name', '')
            if not name.lower().endswith('.zip'):
                continue
            a_prefix, a_ver = _asset_key(name)
            if a_prefix != prefix:
                continue
            ver = a_ver or str(rel.get('tag_name', '')).lstrip('vV')
            if not ver:
                continue
            if best is None or is_newer(ver, best['version']):
                best = {
                    'version':      ver,
                    'download_url': a.get('browser_download_url'),
                    'size_mb':      int(round(a.get('size', 0) / 1048576.0)),
                    'tag':          rel.get('tag_name'),
                    # Release notes double as the admin build's changelog
                    'changelog':    (rel.get('body') or '').strip(),
                    # GitHub's own SHA-256 of the file ("sha256:<hex>"), if provided
                    'sha256':       (str(a.get('digest') or '').split(':', 1)[1].lower()
                                     if str(a.get('digest') or '').lower().startswith('sha256:') else None),
                }
    return best


_ADMIN_LOOKUP_CACHE = {}


def get_admin_build(manifest=None):
    """
    Returns (build_dict, token) for the admin build when a URL and token are
    configured, otherwise (None, None). The build dict points at the newest
    matching release if one can be found, falling back to the configured URL.
    """
    url, token = load_admin_settings()
    if not (url and token):
        return None, None

    steps = ADMIN_DEFAULT_STEPS
    if manifest:
        entry = next((b for b in manifest.get('builds', [])
                      if b.get('id') == ADMIN_BUILD_ID), None)
        if entry and entry.get('firstrun_steps'):
            steps = entry['firstrun_steps']

    latest = None
    cache_key = (url, token)
    if cache_key in _ADMIN_LOOKUP_CACHE:            # one GitHub call per wizard run
        latest = _ADMIN_LOOKUP_CACHE[cache_key]
    else:
        try:
            latest = find_latest_admin_release(url, token)
            _ADMIN_LOOKUP_CACHE[cache_key] = latest
        except Exception as e:
            log(f"Admin release lookup failed: {e}", xbmc.LOGWARNING)

    if latest:
        version, dl_url, size = latest['version'], latest['download_url'], latest['size_mb']
        changelog = latest.get('changelog', '')
        sha256    = latest.get('sha256')
    else:
        m = _RELEASE_URL_RE.match(url)
        version = (_asset_key(m.group(4))[1] if m else None) or '1.0'
        dl_url, size, changelog, sha256 = url, 0, '', None

    return {
        'id':             ADMIN_BUILD_ID,
        'name':           ADMIN_BUILD_NAME,
        'description':    'Personal admin build with pre-configured accounts.',
        'version':        version,
        'download_url':   dl_url,
        'size_mb':        size,
        'firstrun_steps': steps,
        'changelog':      changelog,
        'sha256':         sha256,
        'version_known':  latest is not None,
    }, token


# ---------------------------------------------------------------------------
# First Run bookkeeping
# ---------------------------------------------------------------------------
def read_completed_firstrun(build_id):
    """Steps already completed for build_id, or None if no record exists."""
    try:
        with open(FIRSTRUN_DONE_FILE, 'r') as f:
            data = json.load(f)
        if data.get('build_id') == build_id:
            return list(data.get('steps', []))
    except Exception:
        pass
    return None


def write_completed_firstrun(build_id, steps):
    try:
        ordered = [s for s in ALL_STEPS if s in set(steps)]
        with open(FIRSTRUN_DONE_FILE, 'w') as f:
            json.dump({'build_id': build_id, 'steps': ordered}, f)
    except Exception as e:
        log(f"Could not write {FIRSTRUN_DONE_FILE}: {e}", xbmc.LOGWARNING)


def plan_same_build_update(build_id, new_steps):
    """
    Decides which First Run steps can be carried over and which still need
    to be asked. Returns (carried, pending). Installs made before this
    feature have no completion record; for those, a finished first run
    (no firstrun.txt) is treated as having completed every current step.
    """
    new_steps = [s for s in (new_steps or ALL_STEPS) if s in ALL_STEPS]   # drops retired steps
    completed = read_completed_firstrun(build_id)
    if completed is None:
        completed = new_steps
    carried = [s for s in new_steps if s in completed]
    pending = [s for s in new_steps if s not in completed]
    return carried, pending


# ---------------------------------------------------------------------------
# Snapshot / restore of user settings
# ---------------------------------------------------------------------------
def _rpc(method, params):
    try:
        return json.loads(xbmc.executeJSONRPC(json.dumps(
            {"jsonrpc": "2.0", "method": method, "params": params, "id": 1})))
    except Exception:
        return {}


def get_kodi_setting(setting):
    data = _rpc("Settings.GetSettingValue", {"setting": setting})
    if 'result' in data and 'value' in data['result']:
        return True, data['result']['value']
    return False, None


def save_kodi_settings():
    """
    Writes Kodi's settings to disk now. Kodi otherwise keeps changes made
    through JSON-RPC in memory until it closes normally, so they are lost if
    the device is unplugged or kills Kodi. Changing any skin setting saves
    them all (there is no command just for saving).
    """
    xbmc.executebuiltin('Skin.SetBool(cutcable_settings_saved)', True)


def set_kodi_setting(setting, value):
    """Changes a Kodi setting. Returns True only if Kodi accepted it."""
    data = _rpc("Settings.SetSettingValue", {"setting": setting, "value": value})
    return bool(data) and 'error' not in data


# Kodi 21 has no plain on/off setting for subtitles: the preferred subtitle
# language decides it, and "none" means off. The builds also ship a4kSubtitles
# set to download and show subtitles by itself, which ignores "none", so its
# automatic search has to be switched together with it.
SUBTITLE_SETTING = 'locale.subtitlelanguage'
SUBTITLE_ADDON   = 'service.subtitles.a4ksubtitles'


def set_auto_subtitle_search(on):
    try:
        addon = xbmcaddon.Addon(SUBTITLE_ADDON)
        # Without automatic download, a4kSubtitles would open its search
        # window on every video - so don't switch that on.
        if on and addon.getSetting('general.auto_download') != 'true':
            return
        addon.setSetting('general.auto_search', 'true' if on else 'false')
    except Exception as e:                              # not in this build
        log(f"Automatic subtitle search not changed: {e}")


def set_subtitles(on):
    """Turns subtitles on or off. Returns True if Kodi accepted it."""
    if not on:
        set_auto_subtitle_search(False)
        return set_kodi_setting(SUBTITLE_SETTING, 'none')
    ok, current = get_kodi_setting(SUBTITLE_SETTING)
    if ok and current != 'none':
        return True                                     # already on: keep the language
    set_auto_subtitle_search(True)
    return set_kodi_setting(SUBTITLE_SETTING, 'default')    # same language as Kodi's menus


def get_addon_enabled(addon_id):
    data = _rpc("Addons.GetAddonDetails", {"addonid": addon_id, "properties": ["enabled"]})
    try:
        return bool(data['result']['addon']['enabled'])
    except Exception:
        return None


def _copy_any(src, dst):
    if os.path.isdir(src):
        shutil.copytree(src, dst, dirs_exist_ok=True)
    else:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)


def snapshot_user_settings(steps, build_id=None, copy=True):
    """
    copy=False only lists the files to keep (for updates that leave them in place).

    Call BEFORE wipe_kodi(). Records Kodi settings / addon states and copies
    the files each carried step touches into RESTORE_DIR.
    """
    shutil.rmtree(RESTORE_DIR, ignore_errors=True)
    if copy:
        os.makedirs(RESTORE_DIR, exist_ok=True)

    state = {'steps': list(steps), 'settings': {}, 'addons': {}, 'paths': []}
    for step in steps:
        spec = STEP_PRESERVE.get(step, {})
        for key in spec.get('settings', []):
            ok, val = get_kodi_setting(key)
            if ok:
                state['settings'][key] = val
        for addon_id in spec.get('addons', []):
            enabled = get_addon_enabled(addon_id)
            if enabled is not None:
                state['addons'][addon_id] = enabled
        for rel in spec.get('paths', []):
            src = os.path.join(HOME, rel)
            if os.path.exists(src):
                try:
                    if copy:
                        _copy_any(src, os.path.join(RESTORE_DIR, rel))
                    state['paths'].append(rel)
                except Exception as e:
                    log(f"Snapshot of {rel} failed: {e}", xbmc.LOGWARNING)
    if build_id != ADMIN_BUILD_ID:          # admin accounts come from the build
        for addon_id in OPTIONAL_ACCOUNT_ADDONS:
            if not get_addon_enabled(addon_id):
                continue
            state['addons'][addon_id] = True
            rel = f'userdata/addon_data/{addon_id}'
            src = os.path.join(HOME, rel)
            if os.path.exists(src):
                try:
                    if copy:
                        _copy_any(src, os.path.join(RESTORE_DIR, rel))
                    state['paths'].append(rel)
                except Exception as e:
                    log(f"Snapshot of {rel} failed: {e}", xbmc.LOGWARNING)
    log(f"Snapshot for update: steps={steps} settings={list(state['settings'])} "
        f"addons={state['addons']} paths={state['paths']}")
    return state


def restore_user_files(state):
    """Call AFTER the new build is extracted. Copies saved files back over it."""
    for rel in state.get('paths', []):
        src = os.path.join(RESTORE_DIR, rel)
        if os.path.exists(src):
            try:
                _copy_any(src, os.path.join(HOME, rel))
            except Exception as e:
                log(f"Restore of {rel} failed: {e}", xbmc.LOGWARNING)
    shutil.rmtree(RESTORE_DIR, ignore_errors=True)


def write_post_update(state, name, version):
    """Leaves instructions for service.py to finish the restore on next boot."""
    data = {
        'name':      name,
        'version':   version,
        'settings':  state.get('settings', {}),
        'addons':    state.get('addons', {}),
        'iptv_sync': 'iptv_sync' in state.get('steps', []),
    }
    with open(POST_UPDATE_FILE, 'w') as f:
        json.dump(data, f)


def read_post_update():
    try:
        with open(POST_UPDATE_FILE, 'r') as f:
            return json.load(f)
    except Exception:
        return None


def clear_post_update():
    try:
        if os.path.exists(POST_UPDATE_FILE):
            os.remove(POST_UPDATE_FILE)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# "Remind me later" for update prompts
# ---------------------------------------------------------------------------
# (label, seconds) - None means "don't ask again until a newer version"
SNOOZE_OPTIONS = [
    ("Remind me tomorrow",          1 * 86400),
    ("Remind me in 3 days",         3 * 86400),
    ("Remind me in 1 week",         7 * 86400),
    ("Remind me in 2 weeks",       14 * 86400),
    ("Don't remind me about this version", None),
]


def is_snoozed(build_id, version):
    """
    True while the user has asked to be reminded later about this exact
    build + version. A newer version always clears the snooze.
    """
    try:
        with open(SNOOZE_FILE, 'r') as f:
            data = json.load(f)
    except Exception:
        return False
    if data.get('build_id') != build_id or data.get('version') != version:
        return False
    until = data.get('until')
    if until is None:
        return True
    return time.time() < float(until)


def clear_snooze():
    try:
        if os.path.exists(SNOOZE_FILE):
            os.remove(SNOOZE_FILE)
    except Exception:
        pass


def ask_snooze(build_id, version):
    """
    Shown after the user declines an update. Asks when to be reminded and
    records it. Backing out of the list defaults to tomorrow.
    """
    labels = [label for label, _ in SNOOZE_OPTIONS]
    sel = xbmcgui.Dialog().select("When should we remind you about this update?", labels)
    if sel < 0:
        sel = 0
    label, seconds = SNOOZE_OPTIONS[sel]
    data = {'build_id': build_id, 'version': version,
            'until': None if seconds is None else time.time() + seconds}
    try:
        with open(SNOOZE_FILE, 'w') as f:
            json.dump(data, f)
        log(f"Update {build_id} v{version} snoozed: {label}")
    except Exception as e:
        log(f"Could not save update reminder: {e}", xbmc.LOGWARNING)


# ---------------------------------------------------------------------------
# Update prompt (shared by the startup check and the wizard)
# ---------------------------------------------------------------------------
CHANGELOG_PREVIEW_CHARS = 160


def prompt_update(name, installed, latest, changelog='', heading="Update Available",
                  footer=""):
    """
    Asks whether to update, showing a short "What's new" preview. When there
    is a changelog, a [What's New] button opens the full text and then
    returns to the prompt. Returns True if the user chose to update.
    """
    changelog = (changelog or '').strip()
    msg = (f"A new version of [B]{name}[/B] is available!\n"
           f"Installed: v{installed}   Available: v{latest}\n")
    if changelog:
        preview = ' '.join(changelog.split())
        if len(preview) > CHANGELOG_PREVIEW_CHARS:
            preview = preview[:CHANGELOG_PREVIEW_CHARS].rsplit(' ', 1)[0] + '...'
        msg += f"\n[B]What's new:[/B] {preview}\n"
    msg += "\nWould you like to update now?" + (f"\n{footer}" if footer else "")

    dialog = xbmcgui.Dialog()
    if not changelog or not hasattr(dialog, 'yesnocustom'):
        return bool(dialog.yesno(heading, msg))

    while True:
        # -1 = backed out, 0 = No, 1 = Yes, 2 = What's New
        result = dialog.yesnocustom(heading, msg, "What's New",
                                    nolabel="Not Now", yeslabel="Update")
        if result == 2:
            dialog.textviewer(f"What's new in {name} v{latest}", changelog)
            continue
        return result == 1


# ---------------------------------------------------------------------------
# "Update Kodi" notice for Fire TV
# ---------------------------------------------------------------------------
# Everywhere else a store updates Kodi. On Fire TV it is installed by hand, so
# the wizard tells the user. The version comes from "fire_tv_kodi" in
# builds.json - set it only once the builds work on that version.
KODI_NOTICE_FILE = os.path.join(HOME, 'kodi_notice.json')
KODI_NOTICE_DAYS = 7


def is_fire_tv():
    """Amazon's TV devices all have model names starting with AFT."""
    return bool(xbmc.getCondVisibility('System.Platform.Android')
                and re.search(r';\s*AFT\w+', xbmc.getUserAgent()))


def kodi_notice_due():
    if not is_fire_tv():
        return False
    try:
        with open(KODI_NOTICE_FILE, 'r') as f:
            shown = float(json.load(f)['shown'])
        return not 0 <= time.time() - shown < KODI_NOTICE_DAYS * 86400
    except Exception:
        return True


def show_kodi_notice(manifest):
    """Returns True if the notice was shown."""
    wanted  = str((manifest or {}).get('fire_tv_kodi') or '').strip()
    m       = re.match(r'[\d.]+', xbmc.getInfoLabel('System.BuildVersion') or '')
    running = m.group(0) if m else ''
    if not wanted or not running or not is_newer(wanted, running):
        return False
    log(f"Kodi {running} is older than {wanted}; showing the Fire TV update notice.")
    xbmcgui.Dialog().ok(
        "Kodi Update Available",
        f"Kodi [B]{wanted}[/B] is out; this Fire TV has {running}. Your build and settings are kept.\n\n"
        "1. Close Kodi and open the [B]Downloader[/B] app\n"
        "2. Go to [B]kodi.tv/download/android[/B]\n"
        "3. Choose [B]ARMV7A (32-BIT)[/B], then Install")
    try:
        with open(KODI_NOTICE_FILE, 'w') as f:
            json.dump({'shown': time.time()}, f)
    except Exception as e:
        log(f"Could not save the Kodi notice date: {e}", xbmc.LOGWARNING)
    return True


# ---------------------------------------------------------------------------
# Keep the newest wizard across a build install
# ---------------------------------------------------------------------------
# Build zips contain a copy of this wizard. If that copy is older than the one
# doing the install, the device would boot into the old wizard (which may not
# know how to finish an update). Keep whichever is newer.
WIZARD_KEEP_DIR = os.path.join(HOME, 'cutcable_wizard_keep')


def _addon_xml_version(addon_dir):
    try:
        with open(os.path.join(addon_dir, 'addon.xml'), 'r', encoding='utf-8') as f:
            m = re.search(r'<addon\b[^>]*\bversion="([^"]+)"', f.read())
        return m.group(1) if m else None
    except Exception:
        return None


def stash_running_wizard():
    """Call BEFORE wipe_kodi(). Copies the running wizard aside."""
    try:
        src = xbmcvfs.translatePath(xbmcaddon.Addon(ADDON_ID).getAddonInfo('path'))
        shutil.rmtree(WIZARD_KEEP_DIR, ignore_errors=True)
        shutil.copytree(src, WIZARD_KEEP_DIR,
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        return True
    except Exception as e:
        log(f"Could not stash running wizard: {e}", xbmc.LOGWARNING)
        return False


def restore_newest_wizard():
    """Call AFTER extracting the build. Puts the stashed wizard back if it is newer."""
    try:
        if not os.path.isdir(WIZARD_KEEP_DIR):
            return
        dest     = os.path.join(HOME, 'addons', ADDON_ID)
        running  = _addon_xml_version(WIZARD_KEEP_DIR)
        bundled  = _addon_xml_version(dest) if os.path.isdir(dest) else None
        if running and (bundled is None or is_newer(running, bundled)):
            shutil.rmtree(dest, ignore_errors=True)
            shutil.copytree(WIZARD_KEEP_DIR, dest)
            log(f"Kept wizard v{running} (build contained v{bundled}).")
        else:
            log(f"Build's wizard v{bundled} is current; keeping it.")
    except Exception as e:
        log(f"Could not restore newest wizard: {e}", xbmc.LOGWARNING)
    finally:
        shutil.rmtree(WIZARD_KEEP_DIR, ignore_errors=True)


# ---------------------------------------------------------------------------
# Compiled (binary) add-ons built for a different device
# ---------------------------------------------------------------------------
# Builds are made on Fire TV, so add-ons with compiled code (Live TV,
# InputStream, ...) are built for 32-bit ARM Android. Other devices - e.g.
# Google TV running 64-bit Kodi, Windows, Mac - can't load them. These get
# removed and reinstalled from the official Kodi repository instead.
# Their settings in userdata/addon_data are kept (they aren't device specific).
FRIENDLY_ADDON_NAMES = {
    'pvr.iptvsimple':           'Live TV (IPTV Simple)',
    'pvr.hdhomerun':            'Live TV (HDHomeRun)',
    'inputstream.adaptive':     'Streaming support (InputStream Adaptive)',
    'inputstream.ffmpegdirect': 'Streaming support (FFmpegDirect)',
    'inputstream.rtmp':         'Streaming support (RTMP)',
    'vfs.libarchive':           'Archive support',
    'visualization.starburst':  'Music visualization',
}
_NATIVE_EXT = ('.so', '.dll', '.dylib')


def is_xbox():
    """True on Xbox (and the Microsoft Store version of Kodi on a PC)."""
    return bool(xbmc.getCondVisibility('System.Platform.UWP'))


def is_gaming_build(build):
    """Gaming builds need Kodi's emulator add-ons, which Xbox Kodi doesn't have."""
    return ('iagl' in (build.get('firstrun_steps') or [])
            or 'gaming' in str(build.get('id', '')).lower())


def this_platform():
    """
    Returns (tags, label): the Kodi <platform> names this device can load,
    and a readable description. Uses the Kodi process's own bitness, so a
    32-bit Kodi on 64-bit hardware (typical Fire TV) is reported as armv7.
    """
    import platform, struct
    bits = struct.calcsize('P') * 8
    mach = (platform.machine() or '').lower()
    arm  = mach.startswith(('arm', 'aarch'))
    x86  = mach in ('x86_64', 'amd64', 'i386', 'i686', 'x86')
    cond = xbmc.getCondVisibility

    if cond('System.Platform.Android'):
        if arm:
            tag = 'android-armv7' if bits == 32 else 'android-aarch64'
        elif x86:
            tag = 'android-x86' if bits == 32 else 'android-x86_64'
        else:
            tag = 'android'
        return {'android', tag}, f"{bits}-bit Android"
    # Xbox and the Microsoft Store version of Kodi (UWP) can only load add-ons
    # built for 'windowsstore' - desktop Windows builds don't load there.
    # Check it before desktop Windows, which also reports as Windows.
    if cond('System.Platform.UWP'):
        return {'windowsstore'}, "Xbox / Microsoft Store Kodi"
    if cond('System.Platform.Windows'):
        tag = 'windows-x86_64' if bits == 64 else 'windows-i686'
        return {'windows', 'windx', tag}, "Windows"
    if cond('System.Platform.IOS'):
        return {'ios', 'ios-aarch64', 'darwin_embedded'}, "iOS"
    if cond('System.Platform.TVOS'):
        return {'tvos', 'tvos-aarch64', 'darwin_embedded'}, "Apple TV"
    if cond('System.Platform.OSX'):
        tag = 'osx-arm64' if arm else 'osx-x86_64'
        return {'osx', 'osx64', tag}, "Mac"
    if cond('System.Platform.Linux'):
        return {'linux'}, "Linux"
    return set(), "this device"


def _read_platform_info(addon_dir):
    """Returns (platform_tags, has_native_code) from an add-on folder."""
    try:
        with open(os.path.join(addon_dir, 'addon.xml'), 'r', encoding='utf-8', errors='replace') as f:
            xml = f.read()
    except Exception:
        return None, False
    tags = set()
    for block in re.findall(r'<platform>([^<]*)</platform>', xml):
        tags.update(block.split())
    native = bool(re.search(r'\blibrary_\w+="', xml))
    if not native:
        for _root, _dirs, files in os.walk(addon_dir):
            if any(f.endswith(_NATIVE_EXT) for f in files):
                native = True
                break
    return tags, native


def find_incompatible_addons():
    """
    Add-ons in special://home/addons with compiled code that were built for a
    different platform than this device. Python-only add-ons are never touched.
    """
    base = os.path.join(HOME, 'addons')
    tags_here, _ = this_platform()
    bad = []
    if not tags_here or not os.path.isdir(base):
        return bad          # unknown device type: never remove anything
    for name in sorted(os.listdir(base)):
        path = os.path.join(base, name)
        if not os.path.isdir(path) or name in ('packages', 'temp'):
            continue
        tags, native = _read_platform_info(path)
        if not native or not tags or 'all' in tags:
            continue
        if not (tags & tags_here):
            bad.append(name)
    return bad


# The check above reads thousands of files, so it runs once per installed build
# (and again if Kodi itself changes, e.g. from 32-bit to 64-bit).
PLATFORM_MARKER = os.path.join(HOME, 'platform_checked.json')


def _platform_key():
    build_id, version = get_installed_info()
    return [build_id, version, sorted(this_platform()[0])]


def platform_check_done():
    try:
        with open(PLATFORM_MARKER, 'r') as f:
            return json.load(f) == _platform_key()
    except Exception:
        return False


def mark_platform_checked():
    try:
        with open(PLATFORM_MARKER, 'w') as f:
            json.dump(_platform_key(), f)
    except Exception as e:
        log(f"Could not write {PLATFORM_MARKER}: {e}", xbmc.LOGWARNING)


def remove_addon_folders(addon_ids):
    removed = []
    for addon_id in addon_ids:
        path = os.path.join(HOME, 'addons', addon_id)
        try:
            shutil.rmtree(path)
            removed.append(addon_id)
        except Exception as e:
            log(f"Could not remove {addon_id}: {e}", xbmc.LOGWARNING)
    return removed


# ---------------------------------------------------------------------------
# IAGL game database
# ---------------------------------------------------------------------------
# Builds ship IAGL's zipped database backup but not the unpacked iagl.db
# (saves ~53 MB per gaming build). IAGL only rebuilds iagl.db when it is
# opened from its own main screen; the home-menu shortcuts and widgets open
# its game lists directly and skip that, so IAGL would have no database.
# The wizard therefore unpacks it itself, exactly as IAGL's own restore does.
IAGL_DATA_DIR = os.path.join(HOME, 'userdata', 'addon_data', 'plugin.program.iagl')


_ADDON_REF_RE   = re.compile(r'(?:plugin|script)://([A-Za-z0-9_.\-]+)'
                             r'|Run(?:Addon|Script)\(\s*"?([A-Za-z0-9_\-]+\.[A-Za-z0-9_.\-]+)\s*[,")]')


def read_favourites():
    """Returns the user's favourites.xml text (None if there is none). Call before wipe_kodi()."""
    try:
        with open(FAVOURITES_FILE, 'r', encoding='utf-8') as f:
            text = f.read()
        return text if '<favourite' in text else None
    except Exception:
        return None


def _favourite_entries(text):
    try:
        return [e for e in ET.fromstring(text) if e.tag == 'favourite']
    except Exception:
        return []


def _addons_exist(command):
    """False if the favourite opens an add-on that isn't installed."""
    roots = [os.path.join(HOME, 'addons'), xbmcvfs.translatePath('special://xbmc/addons/')]
    for m in _ADDON_REF_RE.finditer(command or ''):
        addon_id = m.group(1) or m.group(2)
        if not any(os.path.isdir(os.path.join(r, addon_id)) for r in roots):
            return False
    return True


def restore_favourites(saved_text):
    """
    Call AFTER the new build is extracted. Puts the user's favourites back,
    dropping any that open an add-on the new build doesn't have, then adds
    any favourites the build itself ships that the user didn't already have.
    Returns (kept, dropped).
    """
    if not saved_text:
        return 0, 0
    mine = _favourite_entries(saved_text)
    if not mine:
        return 0, 0
    shipped = []
    if os.path.exists(FAVOURITES_FILE):
        with open(FAVOURITES_FILE, 'r', encoding='utf-8', errors='replace') as f:
            shipped = _favourite_entries(f.read())

    kept    = [e for e in mine if _addons_exist(e.text)]
    dropped = len(mine) - len(kept)
    seen    = {(e.text or '').strip() for e in kept}
    merged  = kept + [e for e in shipped if (e.text or '').strip() not in seen]

    root = ET.Element('favourites')
    for e in merged:
        e.tail = '\n'
        root.append(e)
    root.text = '\n'
    os.makedirs(os.path.dirname(FAVOURITES_FILE), exist_ok=True)
    tmp = FAVOURITES_FILE + '.part'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(ET.tostring(root, encoding='unicode') + '\n')
    os.replace(tmp, FAVOURITES_FILE)
    log(f"Favourites restored: kept {len(kept)}, dropped {dropped} (add-on not in this build), "
        f"added {len(merged) - len(kept)} from the build")
    return len(kept), dropped


def repair_iagl_db(progress=None):
    """Creates iagl.db from iagl_backup.db.zip if it is missing. Returns True if created."""
    db     = os.path.join(IAGL_DATA_DIR, 'iagl.db')
    backup = os.path.join(IAGL_DATA_DIR, 'iagl_backup.db.zip')
    if os.path.exists(db) or not os.path.exists(backup):
        return False
    tmp = db + '.part'
    try:
        with zipfile.ZipFile(backup) as z:
            member = next((i for i in z.infolist()
                           if os.path.basename(i.filename) == 'iagl.db'), None)
            if member is None:
                log("IAGL backup has no iagl.db inside; leaving it to IAGL.", xbmc.LOGWARNING)
                return False
            free = shutil.disk_usage(IAGL_DATA_DIR).free
            if free < member.file_size + 50 * 1048576:
                log(f"Not enough space to unpack the IAGL database "
                    f"({member.file_size // 1048576} MB needed, {free // 1048576} MB free).",
                    xbmc.LOGWARNING)
                return False
            if progress:
                progress("Preparing the games database...")
            with z.open(member) as src, open(tmp, 'wb') as dst:
                shutil.copyfileobj(src, dst, 1048576)
        os.replace(tmp, db)
        log(f"Unpacked IAGL database ({member.file_size // 1048576} MB) from its backup.")
        return True
    except Exception as e:
        log(f"Could not unpack the IAGL database: {e}", xbmc.LOGWARNING)
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


# ---------------------------------------------------------------------------
# Video buffer (Kodi 21: Settings > Services > Caching)
# ---------------------------------------------------------------------------
# Kodi 21 ignores the <cache> section of advancedsettings.xml (which is what
# EZ Maintenance+ "USE OPTIMAL" wrote). The real setting is the GUI setting
# filecache.memorysize, which only accepts these values (MB):
CACHE_SIZES_MB = [16, 20, 24, 32, 48, 64, 96, 128, 192, 256, 384, 512, 768, 1024]
CACHE_MARKER   = os.path.join(HOME, 'cache_tuned.json')
UWP_CACHE_MB   = 64     # Xbox apps get ~1 GB of memory (Kodi uses ~3x the buffer)


def device_ram_mb():
    """Total RAM in MB as Kodi reports it, or None."""
    label = xbmc.getInfoLabel('System.Memory(total)') or ''      # e.g. "1937MB"
    m = re.search(r'([\d.]+)\s*(MB|GB)', label, re.I)
    if m:
        value = float(m.group(1))
        return int(value * 1024 if m.group(2).upper() == 'GB' else value)
    try:
        return int(os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES') / 1048576)
    except Exception:
        return None


def recommended_cache_mb(ram_mb):
    """
    Kodi can use roughly 3x the buffer size in RAM, so stay well inside it:
      1 GB devices -> 64 MB, 2 GB -> 128 MB, 3 GB -> 192 MB, 4 GB+ -> 256 MB
    (Android reports a little under the advertised RAM, hence the thresholds.)
    """
    if not ram_mb:
        return None
    if ram_mb < LOW_RAM_MB:
        return 64
    if ram_mb < 2400:
        return 128
    if ram_mb < HIGH_RAM_MB:
        return 192
    return 256


# ---------------------------------------------------------------------------
# Settings that depend on the device (applied by every install)
# ---------------------------------------------------------------------------
# Builds are made on a Fire TV and carry that device's values. After a build is
# unpacked, and before Kodi starts with it, these are set for the device it is
# being installed on.
#
#   memory              buffer        menu size (Android)   artwork stored at
#   under 1.4 GB        64 MB         720p                  512 / 720
#   1.5 - 2 GB          128 MB        1080p                 512 / 720
#   3 GB                192 MB        1080p                 512 / 720
#   4 GB+               256 MB        1080p                 720 / 1080 *
#   Xbox                64 MB         -                     512 / 720
#
# Menu size is only what menus are drawn at; video still plays at full quality.
# * Kodi's own defaults, sharper. Used only with room for the larger files.
LOW_RAM_MB        = 1400
HIGH_RAM_MB       = 3400
GAMING_RAM_MB     = 1700      # a 2 GB device reports about 1800-1950
ARTWORK_SMALL     = {'imageres': 512, 'fanartres': 720}
ARTWORK_LARGE     = {'imageres': 720, 'fanartres': 1080}
ARTWORK_FREE_MB   = 4096
GUISETTINGS       = os.path.join(HOME, 'userdata', 'guisettings.xml')
ADVANCED_SETTINGS = os.path.join(HOME, 'userdata', 'advancedsettings.xml')


def device_profile():
    """What this device is and the values that suit it. None = leave as it is."""
    android, uwp = (bool(xbmc.getCondVisibility(f'System.Platform.{p}')) for p in ('Android', 'UWP'))
    ram = device_ram_mb()
    try:
        free = int(shutil.disk_usage(HOME).free / 1048576)
    except Exception:
        free = 0
    strong = bool(ram and ram >= HIGH_RAM_MB and not uwp and free >= ARTWORK_FREE_MB)
    return {
        'device':  this_platform()[1], 'ram_mb': ram, 'free_mb': free, 'android': android,
        # Xbox gives apps about 1 GB whatever the console has, while Kodi
        # reports the console's full memory.
        'buffer_mb': UWP_CACHE_MB if uwp else recommended_cache_mb(ram),
        'menu_size': (720 if ram < LOW_RAM_MB else 1080) if android and ram else None,
        'artwork':   ARTWORK_LARGE if strong else ARTWORK_SMALL,
    }


def _write_xml(path, text):
    ET.fromstring(text)                               # never write a broken file
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.part'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(text)
    os.replace(tmp, path)


def _tune_guisettings(profile):
    """Edits the unpacked guisettings.xml (Kodi reads it on its next start)."""
    with open(GUISETTINGS, 'r', encoding='utf-8') as f:
        text = f.read()
    if '</settings>' not in text:
        return
    values = {'filecache.memorysize': profile['buffer_mb']}
    if profile['android']:
        values['videoscreen.limitgui'] = profile['menu_size']
    elif profile['device'] != 'this device':
        # The Fire TV's sound outputs and screen mode don't exist here; without
        # these lines Kodi picks this device's own defaults.
        for key in ('audiooutput.audiodevice', 'audiooutput.passthroughdevice',
                    'videoscreen.resolution', 'videoscreen.limitgui'):
            text = _setting_re(key).sub('', text)
    for key, value in values.items():
        if value is None:
            continue
        line = f'<setting id="{key}">{value}</setting>'
        text, found = _setting_re(key).subn(line, text)
        if not found:
            close = text.rfind('</settings>')
            text = text[:close] + f'    {line}\n' + text[close:]
    _write_xml(GUISETTINGS, text)


def _setting_re(key):
    return re.compile(r'<setting id="' + re.escape(key) + r'"(?:[^>]*/>|[^>]*>[^<]*</setting>)')


def _tune_artwork(sizes):
    """
    Sets <imageres>/<fanartres> in advancedsettings.xml. A value other than the
    wizard's own (set by hand in the build) is left alone.
    """
    try:
        with open(ADVANCED_SETTINGS, 'r', encoding='utf-8') as f:
            text = f.read()
    except FileNotFoundError:
        text = '<advancedsettings>\n</advancedsettings>\n'
    root = ET.fromstring(text)
    if root.tag != 'advancedsettings':
        return
    text = re.sub(r'<advancedsettings\s*/>', '<advancedsettings>\n</advancedsettings>', text, count=1)
    for tag, value in sizes.items():
        current = root.find(tag)
        if current is None:
            close = text.rfind('</advancedsettings>')
            text = text[:close].rstrip() + f'\n    <{tag}>{value}</{tag}>\n' + text[close:]
        elif (current.text or '').strip() in (str(ARTWORK_SMALL[tag]), str(ARTWORK_LARGE[tag])):
            text = re.sub(rf'<{tag}>[^<]*</{tag}>', f'<{tag}>{value}</{tag}>', text, count=1)
    _write_xml(ADVANCED_SETTINGS, text)


def tune_for_device():
    """
    Call AFTER a build is unpacked, before Kodi restarts. A problem here never
    stops the install: the build then simply keeps the values it came with.
    """
    try:
        profile = device_profile()
    except Exception as e:
        log(f"Device tuning skipped: {e}", xbmc.LOGWARNING)
        return None
    for what, step in (('guisettings.xml', lambda: _tune_guisettings(profile)),
                       ('advancedsettings.xml', lambda: _tune_artwork(profile['artwork']))):
        try:
            step()
        except Exception as e:
            log(f"Device tuning: {what} left as it was: {e}", xbmc.LOGWARNING)
    log(f"Device tuning: {profile}")
    return profile


# ---------------------------------------------------------------------------
# Kodi 22: streams with unusual file names
# ---------------------------------------------------------------------------
# Kodi 22's FFmpeg refuses HLS streams whose files don't have a usual extension,
# which stops some Live TV channels. InputStream FFmpeg Direct has a setting for
# it (Advanced > Disable strict HLS file extension check), off by default. It
# doesn't exist on Kodi 21, where builds are made, so it is switched on here:
# once per install, so a user who switches it off isn't overruled at every start.
FFMPEGDIRECT = 'inputstream.ffmpegdirect'
HLS_SETTING  = 'disableStrictHLSfileExtensionCheck'
HLS_MARKER   = os.path.join(HOME, 'hls_check_set.json')


def relax_hls_check():
    """
    Returns True once there is nothing left to do. False: try again later, as
    the add-on isn't ready (Kodi 22 first replaces the build's Kodi 21 version).
    """
    m = re.match(r'\d+', xbmc.getInfoLabel('System.BuildVersion') or '')
    if not m:
        return False
    if int(m.group(0)) < 22 or os.path.exists(HLS_MARKER):
        return True
    try:
        value = xbmcaddon.Addon(FFMPEGDIRECT).getSetting(HLS_SETTING)
        if not value:                                  # a version without the setting
            return False
        if value != 'true':
            xbmcaddon.Addon(FFMPEGDIRECT).setSetting(HLS_SETTING, 'true')
            if xbmcaddon.Addon(FFMPEGDIRECT).getSetting(HLS_SETTING) != 'true':
                return False
        with open(HLS_MARKER, 'w') as f:
            json.dump({'set': True}, f)
        log("FFmpeg Direct: strict HLS file extension check is off.")
        return True
    except Exception:                                  # not installed or switched off
        return False


# ---------------------------------------------------------------------------
# Screen calibration (Settings > System > Display > Video calibration)
# ---------------------------------------------------------------------------
# It belongs to the TV, not the build, so every install keeps it: Kodi saves it
# at the end of guisettings.xml, per screen mode, which a build replaces.
# "Zoom" (Interface > Skin) is kept with it; it is used for the same purpose.
_RESOLUTIONS_RE   = re.compile(r'<resolutions\s*/>|<resolutions>.*?</resolutions>', re.S)
CALIBRATION_STASH = os.path.join(HOME, 'screen_calibration.json')   # not removed by a wipe
_MENU_LIMITS      = {'720': (1280, 720), '1080': (1920, 1080)}


def _setting_value(text, key):
    m = re.search(r'<setting id="' + re.escape(key) + r'"[^>]*>([^<]*)</setting>', text)
    return m.group(1).strip() if m else ''


def read_calibration(stash=False):
    """
    This device's calibration, or None if it was never calibrated. Call before
    the build's guisettings.xml replaces the current one. stash=True also keeps
    a copy outside userdata, in case the install fails after Kodi was cleared.
    """
    try:
        with open(GUISETTINGS, 'r', encoding='utf-8') as f:
            text = f.read()
        block = _RESOLUTIONS_RE.search(text)
        block = block.group(0) if block and '<resolution>' in block.group(0) else ''
        zoom  = _setting_value(text, 'lookandfeel.skinzoom')
        saved = {'resolutions': block, 'zoom': zoom if zoom not in ('', '0') else '', 'menu': None}
        if block:
            ET.fromstring(block)
            # The size Kodi draws menus at now; calibration is in those pixels
            limit = _setting_value(text, 'videoscreen.limitgui')
            if xbmc.getCondVisibility('System.Platform.Android'):
                saved['menu'] = _MENU_LIMITS.get(limit) or (
                    (0, 0) if limit == '9999' else (xbmcgui.getScreenWidth(), xbmcgui.getScreenHeight()))
        if block or saved['zoom']:
            if stash:
                with open(CALIBRATION_STASH, 'w', encoding='utf-8') as f:
                    json.dump(saved, f)
            return saved
    except Exception as e:
        log(f"Could not read the screen calibration: {e}", xbmc.LOGWARNING)
    try:                                               # left by an install that failed
        with open(CALIBRATION_STASH, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def _rescale(block, old_menu, new_menu):
    """
    Calibration is stored in menu pixels, so it is converted if the install
    changed the size menus are drawn at. (0, 0) means no limit.
    """
    root = ET.fromstring(block)
    for res in root.findall('resolution'):
        m = re.match(r'(\d+)x(\d+)', res.findtext('description') or '')
        if not m:
            continue
        screen = int(m.group(1)), int(m.group(2))
        (old_w, old_h), (new_w, new_h) = (
            tuple(min(s, limit or s) for s, limit in zip(screen, menu)) for menu in (old_menu, new_menu))
        for path, old, new in (('overscan/left', old_w, new_w), ('overscan/right', old_w, new_w),
                               ('overscan/top', old_h, new_h), ('overscan/bottom', old_h, new_h),
                               ('subtitles', old_h, new_h)):
            item = res.find(path)
            if item is not None and old != new:
                item.text = str(round(int(item.text) * new / old))
    return ET.tostring(root, encoding='unicode')


def restore_calibration(saved):
    """Call AFTER tune_for_device(), which sets the menu size, and before Kodi restarts."""
    if not saved:
        return
    try:
        with open(GUISETTINGS, 'r', encoding='utf-8') as f:
            text = f.read()
        block, close = saved.get('resolutions'), text.rfind('</settings>')
        if close < 0:
            return
        if block:
            if saved.get('menu'):
                limit = _setting_value(text, 'videoscreen.limitgui')
                new   = _MENU_LIMITS.get(limit) or ((0, 0) if limit == '9999' else saved['menu'])
                block = _rescale(block, saved['menu'], new)
            text, found = _RESOLUTIONS_RE.subn(lambda _m: block, text, count=1)
            if not found:
                text = text[:close] + f'    {block}\n' + text[close:]
        if saved.get('zoom'):
            line = f'<setting id="lookandfeel.skinzoom">{int(saved["zoom"])}</setting>'
            text, found = _setting_re('lookandfeel.skinzoom').subn(line, text)
            if not found:
                close = text.rfind('</settings>')
                text = text[:close] + f'    {line}\n' + text[close:]
        _write_xml(GUISETTINGS, text)
        log("Screen calibration kept.")
        if os.path.exists(CALIBRATION_STASH):
            os.remove(CALIBRATION_STASH)
    except Exception as e:
        log(f"Could not put the screen calibration back: {e}", xbmc.LOGWARNING)


def clear_state_files():
    for name in STATE_FILES:
        try:
            os.remove(os.path.join(HOME, name))
        except OSError:
            pass


def finish_install(build_id, version, name, keep_state, carried, pending,
                   firstrun_steps, favourites, maintenance=False, progress=None,
                   calibration=None):
    """
    The last steps of every install, after the build's files are in place.
    keep_state is None for a new install (First Run Setup will run); otherwise
    it holds the settings to put back after an update.
    """
    with open(os.path.join(HOME, 'installed_version.txt'), 'w') as f:
        f.write(f"{build_id}|{version}")
    # Build device's SlyGuy ID / CPU type / last merge time
    reset_slyguy_device_values()
    if favourites:
        restore_favourites(favourites)
    if keep_state is not None:
        write_post_update(keep_state, name, version)
        write_completed_firstrun(build_id, carried)
    # Gaming builds: unpack IAGL's game database (shipped zipped)
    repair_iagl_db(progress=progress)
    tune_for_device()            # buffer, menu size, artwork, sound output
    restore_calibration(calibration)

    if maintenance:
        log(f"Maintenance install of {name} v{version}: First Run Setup skipped.")
    elif keep_state is None or pending:
        with open(FIRSTRUN_FILE, 'w') as f:
            f.write("pending")
        steps = pending if keep_state is not None else firstrun_steps
        if steps:
            with open(FIRSTRUN_STEPS_FILE, 'w') as f:
                f.write(','.join(steps))


# SlyGuy add-ons (IPTV Merge and its Pluto / Samsung / Roku / PBS sources)
# save a few values about the device they run on. A build carries the build
# device's values to every device: its ID, its CPU type (wrong on 64-bit
# boxes and Xbox) and the time of its last guide merge. Clearing them makes
# each device work its own out again on first start. Sources, regions and
# every other setting are left as they are.
SLYGUY_SETTINGS_DB = os.path.join(HOME, 'userdata', 'addon_data', 'script.module.slyguy', 'settings.db')
SLYGUY_DEVICE_VALUES = (
    ('script.module.slyguy', 'mac'),
    ('script.module.slyguy', 'arch'),
    ('plugin.program.iptv.merge', 'userdata_last_run'),
)


def reset_slyguy_device_values():
    """Removes the build device's own SlyGuy values. Returns how many."""
    if not os.path.isfile(SLYGUY_SETTINGS_DB):
        return 0
    try:
        import sqlite3
        con = sqlite3.connect(SLYGUY_SETTINGS_DB, timeout=5)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(settings)")}
            if not {'addon_id', 'key'} <= cols:
                log(f"SlyGuy: unexpected settings layout {sorted(cols)}; left alone.",
                    xbmc.LOGWARNING)
                return 0
            removed = 0
            for addon_id, key in SLYGUY_DEVICE_VALUES:
                removed += con.execute("DELETE FROM settings WHERE addon_id=? AND key=?",
                                       (addon_id, key)).rowcount
            con.commit()
        finally:
            con.close()
    except Exception as e:
        log(f"SlyGuy: could not clear device values: {e}", xbmc.LOGWARNING)
        return 0
    if removed:
        log(f"SlyGuy: cleared {removed} value(s) copied from the build device.")
    return removed


def tune_cache(force=False):
    """
    Sets Kodi's video buffer to suit this device's RAM, once per install
    (the marker is removed whenever a build or Fresh Start is installed, and
    a value the user later changes by hand is left alone). Returns MB set.
    """
    if not force and os.path.exists(CACHE_MARKER):
        return None
    profile   = device_profile()
    ram, size = profile['ram_mb'], profile['buffer_mb']
    if size not in CACHE_SIZES_MB:
        log(f"Buffer: could not determine device RAM ({ram}); leaving Kodi's setting.")
        return None
    _rpc("Settings.SetSettingValue", {"setting": "filecache.memorysize", "value": size})
    ok, value = get_kodi_setting('filecache.memorysize')
    if not ok or value != size:
        log(f"Buffer: Kodi did not accept {size} MB (now {value}).", xbmc.LOGWARNING)
        return None
    try:
        with open(CACHE_MARKER, 'w') as f:
            json.dump({'ram_mb': ram, 'memorysize_mb': size}, f)
    except Exception:
        pass
    log(f"Buffer set to {size} MB for a device with {ram} MB RAM.")
    return size
