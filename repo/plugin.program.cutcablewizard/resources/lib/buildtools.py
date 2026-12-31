"""
Build packaging and publishing for CutCableWizard (admin only).

Packages this device's addons + userdata into a build zip, uploads it to a
GitHub release and records it:
  - Public builds: uploaded to the release named in builds.json (e.g. "Builds"),
    then version / download_url / size_mb / changelog are committed to
    builds.json on GitHub.
  - Admin build: a new release is created in the private admin repo with the
    changelog as its release notes, and the zip is uploaded to it.

Security:
  - Every GitHub call made here uses a VERIFIED TLS connection. If the device
    can't verify GitHub's certificate the publish stops rather than sending
    the token over an unverified connection.
  - The wizard's own settings folder (tokens) is never put in any zip.
  - Public builds leave out the personal-data folders you choose (logins,
    weather location, ...) and have the device name reset.
"""
import os, re, html, json, ssl, time, base64, shutil, zipfile, hashlib, urllib.request, urllib.parse
import xbmc, xbmcgui

from resources.lib import updates

HOME      = updates.HOME
WORK_DIR  = os.path.join(HOME, 'cutcable_build')          # outside addons/userdata
API       = 'https://api.github.com'
MANIFEST_URL = updates.MANIFEST_URL

# Never packaged, for any build
ALWAYS_EXCLUDE = (
    'addons/packages/',
    'addons/temp/',
    'userdata/Thumbnails/',
    f'userdata/addon_data/{updates.ADDON_ID}/',     # admin URL + tokens
    # ReAuthorize's backup of your sign-ins and this device's ID (only kept
    # here on devices that allow no other place)
    'userdata/addon_data/script.module.reauthorize/.reauthorize/',
)
SKIP_FILE_NAMES = {'kodi.log', 'kodi.old.log', '.DS_Store', 'Thumbs.db'}
KEEP_DATABASES  = re.compile(r'^(Addons\d+|ViewModes\d+)\.db$')  # same as existing builds

# Personal data pre-selected for removal from PUBLIC builds (the first-run
# steps set these up per user). You can change the selection when packaging;
# your choice is remembered per build.
DEFAULT_PERSONAL_ADDON_DATA = [
    'weather.multi', 'script.simkl', 'plugin.video.jellycon',
    'plugin.program.iagl', 'script.trakt',
]

# Guide data and caches that are rebuilt on the device anyway (by the Live TV
# guide sync that runs in First Run Setup and after every update). Leaving
# them out makes builds ~35-40% smaller. Configuration is kept: IPTV Merge's
# data.db (your sources), every settings.xml, and all other add-on data.
REGENERATED_DATA = [re.compile(p) for p in (
    r'^userdata/addon_data/plugin\.program\.iptv\.merge/(epg\.xml|playlist\.m3u8)$',
    r'^userdata/addon_data/metalchris\.[^/]+/(thumbs|cache)/',
    r'^userdata/addon_data/plugin\.video\.jet_guide/[^/]*cache[^/]*\.(json|txt)$',   # caches + their timestamps
    r'^userdata/addon_data/plugin\.video\.jet_guide/debug_log\.txt$',
    # Tied to the Fire TV the build was made on, or to your own viewing
    r'^userdata/addon_data/plugin\.video\.jet_guide/(device_uuid\.txt|last_watched\.json|reminders\.json)$',
    # IAGL keeps its game database twice: iagl.db and an identical zipped
    # backup. When iagl.db is missing, IAGL rebuilds it from the backup on
    # first launch, so only the backup needs to ship (saves ~53 MB).
    r'^userdata/addon_data/plugin\.program\.iagl/iagl\.db$',
    # Mad Titan's / The Loop's ID for this device; each device makes its own
    r'^userdata/addon_data/plugin\.video\.(madtitansports|the-loop)/user_uuid\.txt$',
    # This device's YouTube visitor ID; the add-on gets its own
    r'^userdata/addon_data/plugin\.video\.youtube/session\.json$',
)]


def is_regenerated(rel):
    return any(p.search(rel) for p in REGENERATED_DATA)


# Never shown or played on a user's device (~21 MB): add-ons' store screenshots
# and Aeon Nox's start-up videos, unless the build has a start-up video chosen.
_SCREENSHOT = re.compile(r'^addons/[^/]+/(.*/)?screenshots?([-_ ]?\d*|/[^/]+)\.(png|jpe?g|webp|gif)$', re.I)
_INTRO      = re.compile(r'^addons/(skin\.[^/]+)/extras/intro[^/]*\.mp4$', re.I)


def is_unused(rel):
    if _SCREENSHOT.match(rel):
        return True
    m = _INTRO.match(rel)
    if not m:
        return False
    try:
        with open(os.path.join(HOME, 'userdata', 'addon_data', m.group(1), 'settings.xml'),
                  'r', encoding='utf-8', errors='replace') as f:
            chosen = re.search(r'<setting id="startupintro"[^>]*>([^<]+)</setting>', f.read(), re.I)
    except OSError:
        return False
    return not chosen


# ---------------------------------------------------------------------------
# Privacy check for PUBLIC builds
# ---------------------------------------------------------------------------
# Before packaging, every included add-on settings file is checked for values
# that look like logins, passwords, keys or tokens. A value is only flagged if
# it differs from the add-on's own shipped default (many add-ons ship public
# API keys). Flagged values are blanked in the zip; they stay on this device.
SENSITIVE_SETTING_ID = re.compile(
    r'(token|passw|^pass$|pwd|secret|api[._-]?key|auth|session|cookie|refresh|expires|'
    r'username|(^|[._-])user(id)?$|e-?mail|login|account|acct|^pin$|device[._-]?id|uuid|serial|'
    r'client[._-]?id|owner\.stamp)', re.I)
# Add-ons whose credential settings have short, non-obvious names
KNOWN_CREDENTIAL_SETTINGS = {
    'plugin.program.iagl': {'ia_u', 'ia_p', 'discord_username', 'discord_user_id',
                            'discord_user_avatar', 'lobby_username'},
}
_SETTINGS_FILE = re.compile(r'^userdata/addon_data/([^/]+)/settings\.xml$')
_SETTING_EL    = re.compile(r'<setting\s+id="([^"]+)"([^>]*?)(?:/>|>(.*?)</setting>)', re.S)
_DEFAULT_OLD   = re.compile(r'<setting\b(?=[^>]*\bid="([^"]+)")(?=[^>]*\bdefault="([^"]*)")')
_DEFAULT_NEW   = re.compile(r'<setting\b[^>]*\bid="([^"]+)"[^>]*>(?:(?!</setting>).)*?<default>([^<]*)</default>', re.S)
_TRIVIAL       = {'', 'true', 'false', '0', '1', '-1', 'none', 'null', 'default'}
_SECRET_TEXT   = re.compile(rb'(github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|'
                            rb'-----BEGIN [A-Z ]*PRIVATE KEY-----|Bearer\s+[A-Za-z0-9._\-]{20,})')


# ReAuthorize shares your sign-ins with other add-ons and puts them back after
# every install, so they are on any device you have signed in on. Its own button
# for builders closes Kodi, and they return at the next start - so public builds
# get the same clean-up in the zip instead.
REAUTHORIZE_SETTINGS = 'userdata/addon_data/script.module.reauthorize/settings.xml'
SLYGUY_DB            = 'userdata/addon_data/script.module.slyguy/settings.db'


def clean_account_addons(files):
    """
    Public builds only. Returns (rewrites {rel: bytes}, blank {rel: {setting: add-on}}):
      - ReAuthorize's settings start fresh (all sign-ins, keys, owner stamp);
      - "keep watched marks on Trakt/MDBList" choices it made in other add-ons
        go back to their defaults, since users aren't signed in;
      - SlyGuy's settings lose this device's network address and CPU type.
    """
    paths = {rel: full for full, rel, _size in files}
    rewrites, blank = {}, {}
    if REAUTHORIZE_SETTINGS in paths:
        with open(paths[REAUTHORIZE_SETTINGS], 'r', encoding='utf-8', errors='replace') as f:
            text = f.read()
        m = re.search(r'<setting id="pickers\.state"[^>]*>([^<]*)</setting>', text)
        if m and m.group(1).strip():
            try:
                chosen = json.loads(html.unescape(m.group(1))).get('set') or {}
                for key in chosen:
                    addon_id, setting = key.split('|', 1)
                    rel = f'userdata/addon_data/{addon_id}/settings.xml'
                    if rel in paths:
                        blank.setdefault(rel, {}).update({setting: addon_id, setting + '.name': addon_id})
            except Exception as e:
                log(f"Could not read ReAuthorize's watched-mark choices: {e}", xbmc.LOGWARNING)
        rewrites[REAUTHORIZE_SETTINGS] = b'<settings version="2">\n</settings>\n'
    if SLYGUY_DB in paths:
        rewrites[SLYGUY_DB] = _clean_slyguy(paths[SLYGUY_DB])
    return rewrites, blank


def _clean_slyguy(path):
    import sqlite3
    os.makedirs(WORK_DIR, exist_ok=True)
    tmp = os.path.join(WORK_DIR, 'slyguy_clean.db')
    try:
        os.remove(tmp)
    except FileNotFoundError:
        pass
    src, dst = sqlite3.connect(path, timeout=10), sqlite3.connect(tmp)
    try:
        src.backup(dst)
        for addon_id, key in updates.SLYGUY_DEVICE_VALUES:
            dst.execute("DELETE FROM settings WHERE addon_id=? AND key=?", (addon_id, key))
        dst.commit()
        dst.execute("PRAGMA journal_mode=DELETE")
        dst.execute("VACUUM")                          # deleted values don't stay in the file
    finally:
        src.close()
        dst.close()
    with open(tmp, 'rb') as f:
        data = f.read()
    os.remove(tmp)
    return data


# ---------------------------------------------------------------------------
# Pre-publish check
# ---------------------------------------------------------------------------
IPTV_MERGE     = 'plugin.program.iptv.merge'
VERSION_CHECK  = 'service.xbmc.versioncheck'     # replaced by the wizard's own notice
_PVR_INSTANCE  = re.compile(r'^userdata/addon_data/pvr\.iptvsimple/instance-settings-\d+\.xml$')
_ADDONS_DB     = re.compile(r'^userdata/Database/Addons\d+\.db$')
PVR_REFRESH_MINUTES = 120        # the most IPTV Simple allows; every refresh reloads the whole guide
_LOGIN_IN_URL  = re.compile(rb'[?&]username=[^&\s"\'<]+&(?:amp;)?password=[^&\s"\'<]+', re.I)
_LOGIN_COLUMNS = ('password', 'passwd', 'pass', 'pwd', 'credentials', 'mac')   # some servers use a MAC as the login


def _read_db(path):
    import sqlite3
    con = sqlite3.connect('file:' + urllib.parse.quote(path) + '?mode=ro', uri=True, timeout=10)
    try:
        con.execute("SELECT name FROM sqlite_master").fetchall()
        return con
    except sqlite3.OperationalError:     # e.g. unmerged changes that can't be read read-only
        con.close()
        return sqlite3.connect(path, timeout=10)


def _enabled_addons(files):
    """{add-on id: enabled} from Kodi's add-on database."""
    for full, rel, _size in files:
        if _ADDONS_DB.match(rel):
            try:
                con = _read_db(full)
                try:
                    return dict(con.execute("SELECT addonID, enabled FROM installed"))
                finally:
                    con.close()
            except Exception as e:
                log(f"Check: could not read {rel}: {e}", xbmc.LOGWARNING)
    return {}


def disable_in_build(files, addon_ids):
    """{rel: bytes} of the add-on database with these add-ons switched off."""
    import sqlite3
    out = {}
    os.makedirs(WORK_DIR, exist_ok=True)
    for full, rel, _size in files:
        if not _ADDONS_DB.match(rel):
            continue
        tmp = os.path.join(WORK_DIR, 'addons_edit.db')
        if os.path.exists(tmp):
            os.remove(tmp)
        src, dst = sqlite3.connect(full, timeout=10), sqlite3.connect(tmp)
        try:
            src.backup(dst)
            for addon_id in addon_ids:           # disabledReason 1 = switched off by the user
                dst.execute("UPDATE installed SET enabled=0, disabledReason=1 WHERE addonID=?", (addon_id,))
            dst.commit()
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            src.close()
            dst.close()
        with open(tmp, 'rb') as f:
            out[rel] = f.read()
        os.remove(tmp)
    return out


def _pvr_refresh_off(files):
    """[(full, rel)] of IPTV Merge's IPTV Simple entries that never reload the guide."""
    found = []
    for full, rel, _size in files:
        if _PVR_INSTANCE.match(rel):
            with open(full, 'r', encoding='utf-8', errors='replace') as f:
                text = f.read()
            mode = re.search(r'<setting id="m3uRefreshMode"[^>]*>(\d+)<', text)
            if '127.0.0.1' in text and (not mode or mode.group(1) == '0'):
                found.append((full, rel))
    return found


def _turn_on_refresh(path):
    with open(path, 'r', encoding='utf-8', errors='replace') as f:
        text = f.read()
    for key, value in (('m3uRefreshMode', 1), ('m3uRefreshIntervalMins', PVR_REFRESH_MINUTES)):
        line = f'<setting id="{key}">{value}</setting>'
        text, found = re.subn(rf'<setting id="{key}"(?:[^>]*/>|[^>]*>[^<]*</setting>)', line, text)
        if not found:
            text = text.replace('</settings>', f'    {line}\n</settings>')
    return text.encode('utf-8')


def find_server_logins(files):
    """{rel: number of logins} for add-on data files that hold server user names and passwords."""
    found = {}
    for full, rel, size in files:
        if not rel.startswith('userdata/addon_data/') or _SETTINGS_FILE.match(rel):
            continue
        try:
            with open(full, 'rb') as f:
                head = f.read(16)
            if head == b'SQLite format 3\0':
                con, count = _read_db(full), 0
                try:
                    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                    # Logins, not the channels listed under each of them
                    for table in tables:
                        q = table.replace('"', '""')
                        cols = {r[1].lower(): r[1] for r in con.execute(f'PRAGMA table_info("{q}")')}
                        if 'stream_url' in cols or 'stream_id' in cols:
                            continue
                        filled = ' OR '.join(f"\"{cols[c]}\" NOT IN ('', '[]', '{{}}')"
                                             for c in _LOGIN_COLUMNS if c in cols)
                        if filled:
                            count += con.execute(f'SELECT COUNT(*) FROM "{q}" WHERE {filled}').fetchone()[0]
                finally:
                    con.close()
            elif size < 5 * 1048576 and rel.lower().endswith(('.json', '.txt', '.xml', '.m3u', '.m3u8', '.ini')):
                with open(full, 'rb') as f:
                    count = len(set(_LOGIN_IN_URL.findall(f.read())))
            else:
                continue
            if count:
                found[rel] = count
        except Exception as e:
            log(f"Check: could not look inside {rel}: {e}", xbmc.LOGWARNING)
    return found


def pre_publish_check(files, public):
    """
    Looks for things that are easy to forget on the build device and asks what
    to do. Fixes are made in the zip only. Returns (rewrites {rel: bytes},
    [files to leave out], [notes for the summary]) or raises Cancelled.
    """
    dialog = xbmcgui.Dialog()
    rewrites, leave_out, notes, problems = {}, [], [], []
    enabled  = _enabled_addons(files)
    turn_off = [VERSION_CHECK] if enabled.get(VERSION_CHECK) else []

    merge_on = bool(enabled.get(IPTV_MERGE))
    if merge_on:
        problems.append("IPTV Merge is switched on. It would start building the guide before First Run Setup.")
    refresh_off = _pvr_refresh_off(files)
    if refresh_off:
        problems.append("IPTV Simple never reloads the guide, so listings run out if Kodi is left on.")
    if problems:
        answer = dialog.yesnocustom("Pre-publish Check", "\n\n".join(problems), "Publish as is",
                                    nolabel="Cancel", yeslabel="Fix in the build")
        if answer not in (1, 2):
            raise Cancelled()
        if answer == 1:
            if merge_on:
                turn_off.append(IPTV_MERGE)
            for full, rel in refresh_off:
                rewrites[rel] = _turn_on_refresh(full)
            notes.append("Live TV settings fixed in the build")
        else:
            notes.append("[COLOR yellow]Live TV warnings ignored[/COLOR]")

    logins = find_server_logins(files) if public else {}
    if logins:
        lines = [f"{rel.split('addon_data/')[1]}: {n}" for rel, n in logins.items()]
        answer = dialog.yesnocustom(
            "Server Logins Found",
            f"These files hold {sum(logins.values())} server logins, which anyone could "
            "download:\n  - " + "\n  - ".join(lines[:6]) + ("\n  - ..." if len(lines) > 6 else "") +
            "\nWithout them, those add-ons start with empty lists.",
            "Publish them", nolabel="Cancel", yeslabel="Leave out")
        if answer not in (1, 2):
            raise Cancelled()
        if answer == 1:
            leave_out = list(logins)
            notes.append(f"Server logins left out: {len(logins)} file(s)")
        else:
            notes.append("[COLOR yellow]Server logins are included[/COLOR]")

    if turn_off:
        rewrites.update(disable_in_build(files, turn_off))
    if not (problems or logins):
        notes.append("Pre-publish check: no problems found")
    log(f"Pre-publish check: {problems}, logins in {list(logins)}, switched off in the build: {turn_off}")
    return rewrites, leave_out, notes


def find_copies(files, blank, skip=()):
    """
    Files that hold a copy of a removed key or token somewhere else (caches,
    databases, ...). Returns [rel].
    """
    paths, secrets = {rel: full for full, rel, _size in files}, set()
    for rel, ids in {**blank, REAUTHORIZE_SETTINGS: None}.items():
        if rel not in paths:
            continue
        with open(paths[rel], 'r', encoding='utf-8', errors='replace') as f:
            for m in _SETTING_EL.finditer(f.read()):
                value = html.unescape((m.group(3) or '').strip())
                if (ids is None or m.group(1) in ids) and len(value) >= 16 and ' ' not in value \
                        and SENSITIVE_SETTING_ID.search(m.group(1)) and 'client' not in m.group(1):
                    secrets.add(value.encode('utf-8'))
    found = []
    if secrets:
        for full, rel, size in files:
            if rel.startswith('userdata/') and rel not in blank and rel not in skip and size < 20 * 1048576:
                try:
                    with open(full, 'rb') as f:
                        data = f.read()
                except OSError:
                    continue
                if any(s in data for s in secrets):
                    found.append(rel)
    return found


def _own_defaults(text):
    """{setting id: the add-on's default} from its settings definition."""
    out = dict(_DEFAULT_NEW.findall(text))
    out.update(_DEFAULT_OLD.findall(text))
    return out


def find_personal_data(files):
    """
    Returns (settings_to_blank {rel: {setting_id: addon_id}}, files_with_secrets [rel]).
    """
    blank, secret_files = {}, []
    for full, rel, size in files:
        if rel == REAUTHORIZE_SETTINGS:             # replaced as a whole
            continue
        m = _SETTINGS_FILE.match(rel)
        if m:
            addon_id = m.group(1)
            try:
                with open(full, 'r', encoding='utf-8', errors='replace') as f:
                    text = f.read()
            except OSError:
                continue
            default_path = os.path.join(HOME, 'addons', addon_id, 'resources', 'settings.xml')
            try:
                with open(default_path, 'r', encoding='utf-8', errors='replace') as f:
                    defaults = f.read()
            except OSError:
                defaults = ''
            known = KNOWN_CREDENTIAL_SETTINGS.get(addon_id, set())
            own   = _own_defaults(defaults)
            for sm in _SETTING_EL.finditer(text):
                sid, value = sm.group(1), (sm.group(3) or '').strip()
                if value.lower() in _TRIVIAL or (value.isdigit() and len(value) <= 2):
                    continue
                if not (sid in known or SENSITIVE_SETTING_ID.search(sid)):
                    continue
                # The add-on's own shipped default. Short values ("yes") appear in
                # any definition by chance, so those must be this setting's default.
                if value == own.get(sid) or (len(value) >= 16 and value in defaults):
                    continue
                blank.setdefault(rel, {})[sid] = addon_id
            continue
        # Other small text files: look for obvious secrets (tokens, private keys)
        if rel.startswith('userdata/') and size < 2 * 1048576 and \
                rel.lower().endswith(('.json', '.txt', '.xml', '.ini', '.cfg', '.conf')):
            try:
                with open(full, 'rb') as f:
                    if _SECRET_TEXT.search(f.read()):
                        secret_files.append(rel)
            except OSError:
                pass
    return blank, secret_files


def _blank_settings(xml_bytes, setting_ids):
    """Takes the settings out, so Kodi uses the add-on's own default for each."""
    text = xml_bytes.decode('utf-8', errors='replace')
    return re.sub(r'[ \t]*' + _SETTING_EL.pattern + r'[ \t]*\r?\n?',
                  lambda m: '' if m.group(1) in setting_ids else m.group(0),
                  text, flags=re.S).encode('utf-8')


# ---------------------------------------------------------------------------
# Portable artwork paths (all builds)
# ---------------------------------------------------------------------------
# A background or icon picked on this device can be saved with its full path
# (/storage/emulated/0/.../.kodi/userdata/backgrounds/x.jpg), which doesn't
# exist on other devices. In the zip these become special:// paths:
#   .kodi/userdata/...        -> special://profile/...
#   .kodi/addons/... , media  -> special://home/...
#   image outside Kodi's folder -> copied to userdata/backgrounds in the zip
# Nothing on this device is changed.
_ARTWORK_FILES = re.compile(
    r'^(userdata/addon_data/script\.skinshortcuts/[^/]+\.(DATA\.xml|properties)'
    r'|userdata/addon_data/skin\.[^/]+/settings\.xml'
    r'|userdata/favourites\.xml'
    r'|addons/skin\.[^/]+/(.+/)?script-skinshortcuts-includes\.xml)$')
_SHORTCUT_HASHES = re.compile(r'^userdata/addon_data/script\.skinshortcuts/[^/]+\.hash$')
_ROOTS     = r'(?:storage|sdcard|data|mnt|home|root|var|Users)'
_PLAIN_CH  = r"""[^/<>"'|\r\n]"""
_PLAIN     = re.compile(r'(?<![\w:/.%])/' + _ROOTS + r'/(?:' + _PLAIN_CH + r'+/)*?\.kodi/'
                        r'(userdata/|(?=addons/|media/))')
# The same inside image://... and plugin://...?icon=... (URL-encoded)
_ENC_CH    = r"""(?:(?!%2f)[^/<>"'|&\r\n])"""
_ENCODED   = re.compile(r'(?<![\w.%])%2f' + _ROOTS + r'%2f(?:' + _ENC_CH + r'+%2f)*?\.kodi%2f'
                        r'(userdata%2f|(?=addons%2f|media%2f))', re.I)
_IMAGE_EXT = r'\.(?:jpe?g|png|gif|webp|bmp)'
_OUTSIDE   = re.compile(r'(?<![\w:/.%])/' + _ROOTS + r'/(?:' + _PLAIN_CH + r'+/)*?'
                        + _PLAIN_CH + r'+?' + _IMAGE_EXT + r'(?![\w.])', re.I)
_OUTSIDE_ENC = re.compile(r'(?<![\w.%])%2f' + _ROOTS + r'%2f(?:' + _ENC_CH + r'+%2f)*?'
                          + _ENC_CH + r'+?' + _IMAGE_EXT + r'(?![\w.])', re.I)
_PROFILE_IMAGE = re.compile(r'special://profile/([^<>"|\r\n]+?' + _IMAGE_EXT + r')(?![\w.])', re.I)


def _enc(text):
    """URL-encodes the way Kodi does (lower-case hex)."""
    return re.sub(r'%[0-9A-F]{2}', lambda m: m.group(0).lower(), urllib.parse.quote(text, safe="-_.!()"))


def _portable_text(text, outside):
    """
    Returns (new text, number of paths changed). `outside(path)` is called for
    images outside Kodi's folder and returns the special:// path to use, or None.
    """
    count = 0

    def plain(m):
        nonlocal count
        count += 1
        return 'special://profile/' if m.group(1) else 'special://home/'

    def encoded(m):
        nonlocal count
        count += 1
        return _enc('special://profile/' if m.group(1) else 'special://home/')

    def outside_plain(m):
        nonlocal count
        new = outside(m.group(0).replace('&amp;', '&'))
        if not new:
            return m.group(0)
        count += 1
        return new.replace('&', '&amp;') if '&amp;' in m.group(0) else new

    def outside_encoded(m):
        nonlocal count
        new = outside(urllib.parse.unquote(m.group(0)))
        if not new:
            return m.group(0)
        count += 1
        return _enc(new)

    text = _ENCODED.sub(encoded, _PLAIN.sub(plain, text))
    text = text.replace('special://home/userdata/', 'special://profile/')
    return _OUTSIDE_ENC.sub(outside_encoded, _OUTSIDE.sub(outside_plain, text)), count


def make_artwork_portable(files, active_skin=None):
    """
    Works out the changes needed so artwork paths work on every device.
    Returns {'rewrites': {rel: new bytes}, 'extra': files to add (as in
    collect()), 'count': paths changed, 'missing': images that won't be in the
    build (only those the skin in use shows)}.
    """
    present  = {rel for _full, rel, _size in files}
    rewrites, extra, by_path, missing, total = {}, [], {}, set(), 0

    def in_use(rel):
        """False for menus left over from a skin that isn't the active one."""
        m = re.search(r'/(skin\.[^/]+)', rel)
        return not (m and active_skin) or m.group(1).startswith(active_skin)

    def bundle(path):
        if path in by_path:
            return by_path[path]
        result = None
        if os.path.isfile(path):
            stem, ext = os.path.splitext(os.path.basename(path))
            name, n = stem + ext, 1
            while f'userdata/backgrounds/{name}' in present:
                n += 1
                name = f'{stem}-{n}{ext}'
            rel = f'userdata/backgrounds/{name}'
            present.add(rel)
            extra.append((path, rel, os.path.getsize(path)))
            result = f'special://profile/backgrounds/{name}'
        by_path[path] = result
        return result

    for full, rel, _size in files:
        if not _ARTWORK_FILES.match(rel):
            continue
        try:
            with open(full, 'r', encoding='utf-8', newline='') as f:
                text = f.read()
        except (OSError, UnicodeDecodeError) as e:
            log(f"Artwork paths: could not read {rel}: {e}", xbmc.LOGWARNING)
            continue
        new, count = _portable_text(text, bundle)
        if new != text:
            rewrites[rel] = new.encode('utf-8')
            total += count
        if in_use(rel):
            # Setting names like "skinshortcuts-background-<image>" can be left
            # over from menu items that no longer exist; nothing shows those.
            new = re.sub(r'id="skinshortcuts-[^"]*"', '', new)
            missing.update(m.group(0) for m in _OUTSIDE.finditer(new))
            missing.update(urllib.parse.unquote(m.group(0)) for m in _OUTSIDE_ENC.finditer(new))
            missing.update('special://profile/' + p for p in _PROFILE_IMAGE.findall(new)
                           if 'userdata/' + p.replace('&amp;', '&') not in present)

    # Skin Shortcuts keeps a checksum of each menu file and rebuilds all menus
    # on the next start if one doesn't match, so update those as well.
    if rewrites:
        for full, rel, _size in files:
            if not _SHORTCUT_HASHES.match(rel):
                continue
            try:
                with open(full, 'r', encoding='utf-8') as f:
                    entries = json.load(f)
                for entry in entries:
                    key, value = entry[0], entry[1]
                    if key == '::SKINBOOL::':           # setting names contain the image path
                        entry[1] = [_portable_text(v, bundle)[0] if isinstance(v, str) else v
                                    for v in value]
                    elif value and '/.kodi/' in key:
                        inside = key.split('/.kodi/', 1)[1]
                        if inside in rewrites:
                            entry[1] = hashlib.md5(rewrites[inside]).hexdigest()
                rewrites[rel] = json.dumps(entries, indent=4).encode('utf-8')
            except Exception as e:
                log(f"Artwork paths: could not update {rel}: {e}; menus will be rebuilt "
                    "on first start.", xbmc.LOGWARNING)
    return {'rewrites': rewrites, 'extra': extra, 'count': total, 'missing': sorted(missing)}


# Already-compressed files are stored, everything else deflated (faster on Fire TV)
STORE_EXT = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.zip', '.gz', '.7z', '.xbt',
             '.mp3', '.mp4', '.m4a', '.aac', '.ogg', '.flac', '.mkv', '.whl', '.apk'}

_ASSET_RE = re.compile(r'^(.*?)([-_]?v?)(\d+(?:\.\d+)+)\.zip$', re.I)
_RELEASE_URL_RE = re.compile(
    r'https://github\.com/([^/]+)/([^/]+)/releases/download/([^/]+)/([^/?#]+)')
_RAW_URL_RE = re.compile(r'https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)')


class PublishError(Exception):
    pass


class Cancelled(Exception):
    pass


def log(msg, level=xbmc.LOGINFO):
    xbmc.log(f"[CutCableWizard][BuildTools] {msg}", level)


# ---------------------------------------------------------------------------
# Naming / versions
# ---------------------------------------------------------------------------
def next_asset_name(current_name, version):
    """cordcutter_plus-build-1.1.0.zip + 1.1.2 -> cordcutter_plus-build-1.1.2.zip"""
    m = _ASSET_RE.match(current_name or '')
    if m:
        return f"{m.group(1)}{m.group(2) or '-'}{version}.zip"
    base = current_name[:-4] if current_name.lower().endswith('.zip') else current_name
    return f"{base}-{version}.zip"


def suggest_next_version(v):
    parts = re.findall(r'\d+', str(v or ''))
    if not parts:
        return '1.0.0'
    parts = [int(p) for p in parts] + [0] * (3 - len(parts))
    parts[-1] += 1
    return '.'.join(str(p) for p in parts)


# ---------------------------------------------------------------------------
# GitHub API (verified TLS only)
# ---------------------------------------------------------------------------
def _ctx():
    return updates.ssl_context()


def gh(method, url, token, data=None, body=None, headers=None, timeout=60):
    """GitHub API call. Returns parsed JSON (or None). Raises PublishError."""
    hdrs = {
        'Authorization':        f'Bearer {token}',
        'Accept':               'application/vnd.github+json',
        'User-Agent':           'CutCableWizard-Publisher',
        'X-GitHub-Api-Version': '2022-11-28',
    }
    if data is not None:
        body = json.dumps(data).encode('utf-8')
        hdrs['Content-Type'] = 'application/json'
    if headers:
        hdrs.update(headers)
    req = updates.make_request(url, hdrs, data=body, method=method)
    try:
        with urllib.request.urlopen(req, context=_ctx(), timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw.decode('utf-8')) if raw else None
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode('utf-8')).get('message', '')
        except Exception:
            detail = ''
        hint = ''
        if e.code in (401, 403):
            hint = ("\n\nCheck the Publishing Token: it must not be expired and needs "
                    "Contents: Read and write on this repository.")
        elif e.code == 404:
            hint = "\n\nNot found - check the repository/release name and that the token can see this repository."
        raise PublishError(f"GitHub returned {e.code} {e.reason}: {detail}{hint}")
    except ssl.SSLError as e:
        raise PublishError(
            "Could not verify GitHub's security certificate, so nothing was sent.\n\n"
            f"({e})\n\nCheck the device's date and time are correct.")
    except urllib.error.URLError as e:
        if isinstance(getattr(e, 'reason', None), ssl.SSLError):
            raise PublishError(
                "Could not verify GitHub's security certificate, so nothing was sent.\n\n"
                f"({e.reason})\n\nCheck the device's date and time are correct.")
        raise PublishError(f"Network error talking to GitHub: {e.reason}")


def get_release_by_tag(repo, tag, token):
    return gh('GET', f"{API}/repos/{repo}/releases/tags/{urllib.parse.quote(tag)}", token)


class _UploadReader:
    """File reader that reports progress and can be cancelled."""
    def __init__(self, path, progress):
        self.f        = open(path, 'rb')
        self.total    = os.path.getsize(path)
        self.sent     = 0
        self.progress = progress
        self._last    = 0

    def read(self, n=-1):
        chunk = self.f.read(262144)
        self.sent += len(chunk)
        if self.progress and (self.sent - self._last >= 2 * 1048576 or not chunk):
            self._last = self.sent
            if not self.progress(self.sent, self.total):
                raise Cancelled()
        return chunk

    def close(self):
        self.f.close()


def upload_asset(release, zip_path, asset_name, token, progress=None, replace=False, sha256=None):
    """Uploads zip_path to a release. Verifies the stored size and SHA-256. Returns the asset."""
    existing = next((a for a in release.get('assets', []) if a.get('name') == asset_name), None)
    if existing:
        if not replace:
            raise PublishError(f"'{asset_name}' is already in this release.")
        gh('DELETE', existing['url'], token)

    # upload_url looks like https://uploads.github.com/repos/o/r/releases/1/assets{?name,label}
    url    = release['upload_url'].split('{')[0] + '?name=' + urllib.parse.quote(asset_name)
    reader = _UploadReader(zip_path, progress)
    try:
        asset = gh('POST', url, token, body=reader,
                   headers={'Content-Type': 'application/zip',
                            'Content-Length': str(reader.total)},
                   timeout=300)
    finally:
        reader.close()
    if not asset or int(asset.get('size', -1)) != reader.total:
        raise PublishError("The upload finished but GitHub reports a different file size. "
                           "builds.json was not changed.")
    digest = str(asset.get('digest') or '').lower()
    if sha256 and digest.startswith('sha256:') and digest.split(':', 1)[1] != sha256.lower():
        raise PublishError("The upload finished but GitHub's checksum doesn't match the file "
                           "that was built. builds.json was not changed.")
    return asset


# ---------------------------------------------------------------------------
# builds.json editing (keeps formatting; only the four fields change)
# ---------------------------------------------------------------------------
def _find_build_block(text, build_id):
    idm = re.search(r'"id"\s*:\s*' + re.escape(json.dumps(build_id)), text)
    if not idm:
        return None
    depth, in_str, esc, start = 0, False, False, -1
    for i, c in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif c == '\\':
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == '{':
            depth += 1
            if depth == 2:
                start = i
        elif c == '}':
            if depth == 2 and start <= idm.start() < i:
                return start, i + 1
            depth -= 1
    return None


def _set_field(block, key, raw):
    pat = re.compile('("' + re.escape(key) + r'"\s*:\s*)("(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?|true|false|null)')
    if not pat.search(block):
        return None
    return pat.sub(lambda m: m.group(1) + raw, block, count=1)


def edit_manifest_text(text, build_id, version, url, size_mb, changelog, sha256=None):
    loc = _find_build_block(text, build_id)
    if not loc:
        raise PublishError(f"'{build_id}' was not found in builds.json.")
    block = text[loc[0]:loc[1]]
    nl    = '\r\n' if '\r\n' in text else '\n'
    for key, raw in (('version', json.dumps(version)),
                     ('download_url', json.dumps(url)),
                     ('size_mb', str(int(size_mb)))):
        new = _set_field(block, key, raw)
        if new is None:
            raise PublishError(f"Field '{key}' missing for '{build_id}' in builds.json.")
        block = new
    extra = []
    if changelog:
        extra.append(('changelog', json.dumps(changelog, ensure_ascii=False)))
    if sha256:
        extra.append(('sha256', json.dumps(sha256)))
    for key, raw in extra:
        new = _set_field(block, key, raw)
        if new is None:
            m = re.search(r'(?m)^([ \t]*)"size_mb"\s*:\s*-?\d+(?:\.\d+)?', block)
            if not m:
                raise PublishError(f"Could not add {key} to builds.json.")
            new = block[:m.end()] + f',{nl}{m.group(1)}"{key}": {raw}' + block[m.end():]
        block = new
    out = text[:loc[0]] + block + text[loc[1]:]

    # Validate
    entry = next(b for b in json.loads(out)['builds'] if b.get('id') == build_id)
    if (entry.get('version') != version or entry.get('download_url') != url or
            int(entry.get('size_mb', -1)) != int(size_mb) or
            (changelog and entry.get('changelog') != changelog) or
            (sha256 and entry.get('sha256') != sha256)):
        raise PublishError("builds.json did not read back as expected; not saved.")
    return out


def update_manifest_on_github(token, build_id, version, url, size_mb, changelog, name, sha256=None):
    m = _RAW_URL_RE.match(MANIFEST_URL)
    owner, repo, branch, path = m.groups()
    api = f"{API}/repos/{owner}/{repo}/contents/{path}"
    for attempt in range(2):                  # retry once if main moved underneath us
        meta = gh('GET', f"{api}?ref={branch}", token)
        text = base64.b64decode(meta['content']).decode('utf-8')
        new  = edit_manifest_text(text, build_id, version, url, size_mb, changelog, sha256)
        try:
            gh('PUT', api, token, data={
                'message': f"Publish {name} v{version}",
                'content': base64.b64encode(new.encode('utf-8')).decode('ascii'),
                'sha':     meta['sha'],
                'branch':  branch,
            })
            return
        except PublishError as e:
            if attempt == 0 and '409' in str(e):
                continue
            raise


# ---------------------------------------------------------------------------
# Packaging
# ---------------------------------------------------------------------------
def list_addon_data():
    """[(folder_name, size_bytes)] for userdata/addon_data, largest first."""
    base = os.path.join(HOME, 'userdata', 'addon_data')
    out  = []
    if not os.path.isdir(base):
        return out
    for name in sorted(os.listdir(base)):
        full = os.path.join(base, name)
        if not os.path.isdir(full) or name == updates.ADDON_ID:
            continue
        size = 0
        for root, _dirs, files in os.walk(full):
            for f in files:
                try:
                    size += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        out.append((name, size))
    return out


def collect(excluded_addon_data, stats=None):
    """
    Walks addons/ and userdata/. Returns (dirs, files[(abs, rel, size)], total_bytes).
    If a dict is passed as stats, it receives the count/bytes of regenerated
    guide data that was left out.
    """
    if stats is not None:
        stats.update(skipped_files=0, skipped_bytes=0)
    excluded_prefixes = ALWAYS_EXCLUDE + tuple(
        f'userdata/addon_data/{n}/' for n in excluded_addon_data)
    dirs, files, total = [], [], 0
    for top in ('addons', 'userdata'):
        base = os.path.join(HOME, top)
        if not os.path.isdir(base):
            continue
        for root, dnames, fnames in os.walk(base):
            rel_root = os.path.relpath(root, HOME).replace(os.sep, '/') + '/'
            # prune excluded directories
            keep = []
            for d in sorted(dnames):
                rel_d = rel_root + d + '/'
                if d == '__pycache__' or rel_d.startswith(excluded_prefixes):
                    continue
                if rel_root == 'userdata/Database/':
                    continue                           # no sub-folders of Database
                keep.append(d)
            dnames[:] = keep
            if rel_root.startswith(excluded_prefixes):
                continue
            dirs.append(rel_root)
            for f in sorted(fnames):
                full = os.path.join(root, f)
                rel  = rel_root + f
                if f in SKIP_FILE_NAMES or f.endswith('.pyc') or os.path.islink(full):
                    continue
                # SQLite side files: the database itself is captured as one
                # consistent snapshot instead (see _sqlite_snapshot)
                if f.endswith(('.db-wal', '.db-shm', '.db-journal')):
                    continue
                if rel_root == 'userdata/Database/' and not KEEP_DATABASES.match(f):
                    continue
                try:
                    size = os.path.getsize(full)
                except OSError:
                    continue
                if is_unused(rel):
                    continue
                if is_regenerated(rel):
                    if stats is not None:
                        stats['skipped_files'] += 1
                        stats['skipped_bytes'] += size
                    continue
                files.append((full, rel, size))
                total += size
    return dirs, files, total


def _sqlite_snapshot(path):
    """
    For a SQLite database in WAL mode (has a -wal file next to it, e.g.
    SlyGuy's settings.db), returns a temp file holding a consistent copy that
    includes the not-yet-merged changes. Returns None if not needed/possible.
    """
    if not os.path.exists(path + '-wal'):
        return None
    try:
        import sqlite3
        tmp = os.path.join(WORK_DIR, 'snapshot_' + hashlib.sha1(path.encode()).hexdigest()[:12] + '.db')
        os.makedirs(WORK_DIR, exist_ok=True)
        src = sqlite3.connect(path, timeout=10)          # read only; nothing is written
        dst = sqlite3.connect(tmp)
        with dst:
            src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")
        dst.close()
        src.close()
        return tmp
    except Exception as e:
        log(f"Could not snapshot {path}: {e}; copying the file as-is", xbmc.LOGWARNING)
        return None


def _clean_guisettings(xml_bytes, public):
    """
    Removes identifiers tied to the device the build was made on:
      - services.deviceuuid (all builds): Kodi's unique ID for this device,
        used for UPnP/casting. Left empty, Kodi generates a new one on first
        start, so each install gets its own.
      - services.devicename (public builds): reset to "Kodi"; First Run Setup
        asks for a name.
      - screen calibration and zoom (all builds): they suit this device's TV.
    """
    text = xml_bytes.decode('utf-8', errors='replace')
    text = re.sub(r'<setting id="services\.deviceuuid"[^>]*?(?:/>|>.*?</setting>)',
                  '<setting id="services.deviceuuid" default="true"></setting>',
                  text, flags=re.S)
    text = re.sub(r'<resolutions>.*?</resolutions>', '<resolutions />', text, flags=re.S)
    text = re.sub(r'<setting id="lookandfeel\.skinzoom"[^>]*?(?:/>|>.*?</setting>)',
                  '<setting id="lookandfeel.skinzoom" default="true">0</setting>', text, flags=re.S)
    if public:
        text = re.sub(r'<setting id="services\.devicename"[^>]*>.*?</setting>',
                      '<setting id="services.devicename" default="true">Kodi</setting>',
                      text, flags=re.S)
    return text.encode('utf-8')


def make_zip(zip_path, dirs, files, total, public, progress=None, blank=None, rewrites=None):
    """
    Writes the build zip. progress(done_bytes, total_bytes, label) -> False to cancel.
    blank: {rel: {setting_id, ...}} values to blank in those settings files.
    rewrites: {rel: bytes} contents to use instead of the file on this device.
    """
    blank, rewrites = blank or {}, rewrites or {}
    os.makedirs(os.path.dirname(zip_path), exist_ok=True)
    done, skipped = 0, []
    try:
        with zipfile.ZipFile(zip_path, 'w', allowZip64=True) as zf:
            for d in dirs:
                info = zipfile.ZipInfo(d)
                info.external_attr = (0o40775 << 16) | 0x10
                zf.writestr(info, b'')
            last = 0
            for full, rel, size in files:
                ext   = os.path.splitext(rel)[1].lower()
                ctype = zipfile.ZIP_STORED if ext in STORE_EXT else zipfile.ZIP_DEFLATED
                try:
                    if rel == 'userdata/guisettings.xml' or rel in blank or rel in rewrites:
                        if rel in rewrites:
                            data = rewrites[rel]
                        else:
                            with open(full, 'rb') as f:
                                data = f.read()
                        if rel == 'userdata/guisettings.xml':
                            data = _clean_guisettings(data, public)
                        if rel in blank:
                            data = _blank_settings(data, set(blank[rel]))
                        zf.writestr(zipfile.ZipInfo.from_file(full, rel), data,
                                    compress_type=ctype)
                    elif rel.endswith('.db') and os.path.exists(full + '-wal'):
                        snap = _sqlite_snapshot(full)
                        zf.write(snap or full, rel, compress_type=ctype, compresslevel=6)
                        if snap:
                            os.remove(snap)
                    else:
                        zf.write(full, rel, compress_type=ctype, compresslevel=6)
                except FileNotFoundError:
                    skipped.append(rel)             # removed while packaging
                done += size
                if progress and (done - last >= 4 * 1048576 or done == total):
                    last = done
                    if not progress(done, total, rel):
                        raise Cancelled()
        with zipfile.ZipFile(zip_path, 'r') as zf:     # sanity check
            names = set(zf.namelist())
        missing = [rel for _, rel, _ in files if rel not in names and rel not in skipped]
        if missing:
            raise PublishError(f"The zip is missing {len(missing)} files (e.g. {missing[0]}).")
    except BaseException:
        try:
            os.remove(zip_path)
        except OSError:
            pass
        raise
    if skipped:
        log(f"Skipped {len(skipped)} files that disappeared while packaging: {skipped[:5]}")
    return os.path.getsize(zip_path)


# ---------------------------------------------------------------------------
# Clean-up of older build files
# ---------------------------------------------------------------------------
# After a publish we keep the new file AND the one it replaced (devices can
# see the old builds.json for a few minutes), and delete anything older for
# that same build. Only files whose name matches this build's pattern are
# touched, so other builds in the same release are never affected.
def cleanup_public_release(repo, tag, token, new_name, replaced_name):
    prefix  = updates._asset_key(new_name)[0]
    release = get_release_by_tag(repo, tag, token)
    removed = []
    for a in release.get('assets', []):
        name = a.get('name', '')
        if name in (new_name, replaced_name) or not name.lower().endswith('.zip'):
            continue
        if updates._asset_key(name)[0] != prefix:
            continue
        gh('DELETE', a['url'], token)
        removed.append(name)
    return removed


def cleanup_admin_releases(repo, token, new_name, keep=2):
    """
    Admin builds get one release each. Keeps the newest `keep` releases for
    this build and deletes older ones (release + tag). A release is only
    touched if every zip in it belongs to this build.
    """
    prefix   = updates._asset_key(new_name)[0]
    releases = gh('GET', f"{API}/repos/{repo}/releases?per_page=100", token) or []
    mine = []
    for rel in releases:
        zips = [a['name'] for a in rel.get('assets', []) if a.get('name', '').lower().endswith('.zip')]
        if not zips or any(updates._asset_key(z)[0] != prefix for z in zips):
            continue
        ver = updates._asset_key(zips[0])[1] or str(rel.get('tag_name', '')).lstrip('vV')
        mine.append((ver, rel))
    ordered = []
    for ver, rel in mine:                        # newest first
        i = 0
        while i < len(ordered) and not updates.is_newer(ver, ordered[i][0]):
            i += 1
        ordered.insert(i, (ver, rel))
    removed = []
    for ver, rel in ordered[keep:]:
        gh('DELETE', rel['url'], token)
        tag = rel.get('tag_name')
        if tag:
            try:
                gh('DELETE', f"{API}/repos/{repo}/git/refs/tags/{urllib.parse.quote(tag)}", token)
            except PublishError as e:
                log(f"Could not delete tag {tag}: {e}", xbmc.LOGWARNING)
        removed.append(rel.get('name') or tag)
    return removed


# ---------------------------------------------------------------------------
# Interactive flow
# ---------------------------------------------------------------------------
def _input(heading, default=''):
    return xbmcgui.Dialog().input(heading, defaultt=default).strip()


def _input_changelog(version, max_lines=8):
    """
    One on-screen-keyboard entry per line (the Kodi keyboard has no line-break
    key). Leave an entry empty to finish. Shows the result to confirm or redo.
    """
    dialog = xbmcgui.Dialog()
    while True:
        lines = []
        while len(lines) < max_lines:
            hint = "most important first" if not lines else "leave empty to finish"
            text = _input(f"What's new in v{version} - line {len(lines) + 1} ({hint})")
            if not text:
                break
            lines.append(text)
        if not lines:
            return ''
        preview = '\n'.join(f"  {l}" for l in lines)
        if dialog.yesno(f"What's new in v{version}", preview,
                        nolabel="Re-enter", yeslabel="Use this"):
            return '\n'.join(lines)


def _fmt_mb(n):
    return f"{n / 1048576.0:.0f} MB"


def _choose_exclusions(build_id, public):
    remembered = (updates.get_config_value('build_excludes') or {}).get(build_id)
    folders    = list_addon_data()
    if not folders:
        return []
    if remembered is None:
        remembered = DEFAULT_PERSONAL_ADDON_DATA if public else []
    labels    = [f"{name}  ({_fmt_mb(size)})" for name, size in folders]
    preselect = [i for i, (name, _) in enumerate(folders) if name in remembered]
    heading   = ("Leave OUT these addon settings (logins, personal data)"
                 if public else "Leave OUT these addon settings (optional)")
    sel = xbmcgui.Dialog().multiselect(heading, labels, preselect=preselect)
    if sel is None:
        raise Cancelled()
    chosen = [folders[i][0] for i in sel]
    excludes = updates.get_config_value('build_excludes') or {}
    excludes[build_id] = chosen
    updates.set_config_value('build_excludes', excludes)
    return chosen


def _targets(manifest):
    """Builds that can be published from here: builds.json entries + Admin."""
    targets = []
    for b in (manifest or {}).get('builds', []):
        m = _RELEASE_URL_RE.match(b.get('download_url', ''))
        if not m:
            continue
        owner, repo, tag, fname = m.groups()
        targets.append({'id': b['id'], 'name': b['name'], 'version': b.get('version', ''),
                        'repo': f"{owner}/{repo}", 'tag': tag, 'file': fname,
                        'public': True, 'changelog': b.get('changelog', '')})
    admin_url, admin_token = updates.load_admin_settings()
    if admin_url and admin_token:
        m = _RELEASE_URL_RE.match(admin_url)
        if m:
            owner, repo, tag, fname = m.groups()
            latest = None
            try:
                latest = updates.find_latest_admin_release(admin_url, admin_token)
            except Exception as e:
                log(f"Admin release lookup failed: {e}", xbmc.LOGWARNING)
            cur_file = (latest['download_url'].rsplit('/', 1)[-1] if latest else fname)
            targets.append({'id': updates.ADMIN_BUILD_ID, 'name': updates.ADMIN_BUILD_NAME,
                            'version': latest['version'] if latest else (updates._asset_key(fname)[1] or '1.0'),
                            'repo': f"{owner}/{repo}", 'tag': None, 'file': cur_file,
                            'public': False, 'changelog': ''})
    return targets


def package_and_publish(manifest):
    dialog = xbmcgui.Dialog()

    admin_url, admin_token = updates.load_admin_settings()
    if not (admin_url and admin_token):
        dialog.ok("Package & Publish", "Set the Admin Build URL and Access Token first.")
        return

    token = updates.load_publish_token()
    if not token:
        dialog.ok("Package & Publish",
                  "A Publishing Token is needed to upload builds.\n\n"
                  "Add it under Admin Settings > Publishing Token.")
        return

    targets = _targets(manifest)
    if not targets:
        dialog.ok("Package & Publish", "Could not load the build list. Check the internet connection.")
        return

    installed_id, installed_ver = updates.get_installed_info()
    labels = [f"{t['name']}  |  v{t['version']}" + ("  [COLOR yellow](installed)[/COLOR]"
              if t['id'] == installed_id else "") for t in targets]
    sel = dialog.select("Which build is this device?", labels)
    if sel < 0:
        return
    t = targets[sel]

    if installed_id and installed_id != t['id'] and not dialog.yesno(
            "Different Build Installed",
            f"This device has [B]{next((x['name'] for x in targets if x['id'] == installed_id), installed_id)}[/B] installed, "
            f"but you chose [B]{t['name']}[/B].\n\n"
            "The zip will contain whatever is on this device now. Continue?"):
        return

    # ── Version and changelog ────────────────────────────────────────────
    version = _input(f"{t['name']}: new version (current v{t['version']})",
                     suggest_next_version(t['version']))
    if not version:
        return
    if not re.fullmatch(r'\d+(\.\d+)+', version):
        dialog.ok("Package & Publish", f"'{version}' isn't a version number like 1.2.0.")
        return
    if not updates.is_newer(version, t['version']) and not dialog.yesno(
            "Version Not Newer",
            f"v{version} is not newer than v{t['version']}, so devices won't be prompted "
            "to update.\n\nPublish anyway?"):
        return

    changelog = _input_changelog(version)
    if not changelog and not dialog.yesno(
            "No Changelog", "No changelog entered. Publish without one?"):
        return

    asset_name = next_asset_name(t['file'], version)

    # ── Check GitHub before spending time zipping ────────────────────────
    dp = xbmcgui.DialogProgress()
    dp.create("Package & Publish", "Checking GitHub...")
    try:
        if t['public']:
            release = get_release_by_tag(t['repo'], t['tag'], token)
            if release.get('draft'):
                raise PublishError(f"Release '{t['tag']}' is a draft; publish it on GitHub first.")
            replace = False
            if any(a.get('name') == asset_name for a in release.get('assets', [])):
                dp.close()
                if not dialog.yesno("File Already Uploaded",
                                    f"[B]{asset_name}[/B] is already in the '{t['tag']}' release.\n\n"
                                    "Replace it?"):
                    return
                replace = True
                dp.create("Package & Publish", "Checking GitHub...")
            # confirm builds.json is reachable/editable before zipping
            m = _RAW_URL_RE.match(MANIFEST_URL)
            gh('GET', f"{API}/repos/{m.group(1)}/{m.group(2)}/contents/{m.group(4)}?ref={m.group(3)}", token)
        else:
            gh('GET', f"{API}/repos/{t['repo']}", token)
            replace = False
    except PublishError as e:
        dp.close()
        dialog.ok("GitHub Check Failed", str(e))
        return
    dp.close()

    # ── What to leave out ────────────────────────────────────────────────
    try:
        excluded = _choose_exclusions(t['id'], t['public'])
    except Cancelled:
        return

    stats = {}
    dirs, files, total = collect(excluded, stats)

    try:
        checked, leave_out, notes = pre_publish_check(files, t['public'])
    except Cancelled:
        return
    if leave_out:
        gone   = set(leave_out)
        total -= sum(sz for _, rel, sz in files if rel in gone)
        files  = [x for x in files if x[1] not in gone]

    # Public builds: blank any logins/keys/tokens found in included settings
    blank, cleaned = {}, {}
    if t['public']:
        blank, secret_files = find_personal_data(files)
        cleaned, choices = clean_account_addons(files)
        secret_files += [r for r in find_copies(files, blank, cleaned) if r not in secret_files]
        for rel, ids in choices.items():
            blank.setdefault(rel, {}).update(ids)
        if blank or secret_files:
            found = [f"{list(v.values())[0]}: {', '.join(sorted(v))}" for v in blank.values()]
            found += [f"{rel.split('addon_data/')[-1]} (whole file)" for rel in secret_files]
            log(f"Privacy check flagged: {found}")
            if not dialog.yesno(
                    "Personal Data Found",
                    "These look like logins, passwords or keys and would be published:\n\n  - "
                    + "\n  - ".join(found[:12]) + ("\n  - ..." if len(found) > 12 else "") +
                    "\n\nThey will be removed from the public build (they stay on this device).",
                    nolabel="Cancel", yeslabel="Remove & continue"):
                return
            if secret_files:
                drop = set(secret_files)
                total -= sum(sz for _, rel, sz in files if rel in drop)
                files = [x for x in files if x[1] not in drop]

    # Backgrounds and icons: make sure their paths work on every device
    _ok, skin = updates.get_kodi_setting('lookandfeel.skin')
    art = make_artwork_portable(files, skin)
    if art['extra']:
        files += art['extra']
        total += sum(sz for _, _, sz in art['extra'])
        if 'userdata/backgrounds/' not in dirs:
            dirs.append('userdata/backgrounds/')
    log(f"Artwork paths: {art['count']} changed, {len(art['extra'])} image(s) added, "
        f"missing: {art['missing']}")
    if art['missing'] and not dialog.yesno(
            "Missing Artwork",
            "The menus use these images, but they won't be in the build, so they would be "
            "blank on other devices:\n\n  - " + "\n  - ".join(art['missing'][:8])
            + ("\n  - ..." if len(art['missing']) > 8 else ""),
            nolabel="Cancel", yeslabel="Publish anyway"):
        return

    free = shutil.disk_usage(HOME).free
    need = int(total * 0.85) + 100 * 1048576
    if free < need and not dialog.yesno(
            "Low Storage",
            f"The build is about {_fmt_mb(total)} before compression and this device has "
            f"{_fmt_mb(free)} free.\n\nPackaging may run out of space. Try anyway?"):
        return

    summary = (f"[B]{t['name']} v{version}[/B]\n"
               f"File: {asset_name}\n"
               f"Contents: {len(files)} files, {_fmt_mb(total)} before compression\n"
               + (f"Guide data rebuilt on the device (left out): {_fmt_mb(stats['skipped_bytes'])}\n"
                  if stats.get('skipped_bytes') else "")
               + (f"Left out: {', '.join(excluded)}\n" if excluded else "")
               + (f"Personal data removed: {sum(len(v) for v in blank.values())} setting(s)\n" if blank else "")
               + ''.join(f"{n}\n" for n in notes)
               + ("ReAuthorize reset: none of your sign-ins are included\n"
                  if REAUTHORIZE_SETTINGS in cleaned else "")
               + (f"Background/icon paths made portable: {art['count']}\n" if art['count'] else "")
               + (f"Images copied into the build: "
                  f"{', '.join(os.path.basename(r) for _, r, _ in art['extra'])}\n" if art['extra'] else "")
               + (f"What's new:\n" + '\n'.join(f"  {l}" for l in changelog.splitlines()) + "\n" if changelog else "")
               + ("Device name reset to 'Kodi'.\n" if t['public'] else
                  "[COLOR yellow]Admin build: logins are included; goes to your PRIVATE repo.[/COLOR]\n")
               + "\nPackaging can take 10+ minutes on a Fire TV. Start?")
    if not dialog.yesno("Package & Publish", summary):
        return

    # ── Zip ──────────────────────────────────────────────────────────────
    zip_path = os.path.join(WORK_DIR, asset_name)
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    dp = xbmcgui.DialogProgress()
    dp.create("Packaging Build", "Starting...")
    started = time.time()

    def zprog(done, tot, label):
        pct = int(done * 100 / tot) if tot else 100
        dp.update(pct, f"Packaging {_fmt_mb(done)} of {_fmt_mb(tot)}\n{label[-60:]}")
        return not dp.iscanceled()

    try:
        zip_size = make_zip(zip_path, dirs, files, total, t['public'], zprog, blank, {**checked, **cleaned, **art['rewrites']})
    except Cancelled:
        dp.close()
        dialog.ok("Package & Publish", "Cancelled. Nothing was uploaded.")
        return
    except Exception as e:
        dp.close()
        shutil.rmtree(WORK_DIR, ignore_errors=True)
        dialog.ok("Packaging Failed", f"{e}\n\nNothing was uploaded.")
        return
    dp.close()
    size_mb = int(round(zip_size / 1048576.0))
    h = hashlib.sha256()
    with open(zip_path, 'rb') as f:
        for chunk in iter(lambda: f.read(1048576), b''):
            h.update(chunk)
    zip_sha256 = h.hexdigest()
    log(f"Packaged {asset_name}: {size_mb} MB in {int(time.time() - started)}s")

    # ── Upload + record, with retry ──────────────────────────────────────
    while True:
        dp = xbmcgui.DialogProgress()
        dp.create("Publishing Build", f"Uploading {asset_name}...")

        def uprog(sent, tot):
            dp.update(int(sent * 100 / tot) if tot else 100,
                      f"Uploading {_fmt_mb(sent)} of {_fmt_mb(tot)}")
            return not dp.iscanceled()

        try:
            if t['public']:
                release = get_release_by_tag(t['repo'], t['tag'], token)
                asset   = upload_asset(release, zip_path, asset_name, token, uprog, replace, zip_sha256)
                dl_url  = f"https://github.com/{t['repo']}/releases/download/{t['tag']}/{asset_name}"
                dp.update(100, "Updating builds.json...")
                update_manifest_on_github(token, t['id'], version, dl_url, size_mb,
                                          changelog, t['name'], zip_sha256)
            else:
                tag = f"admin-{version}"
                try:
                    release = gh('POST', f"{API}/repos/{t['repo']}/releases", token, data={
                        'tag_name': tag, 'name': f"{t['name']} v{version}",
                        'body': changelog, 'draft': False, 'prerelease': False})
                except PublishError as e:
                    if '422' not in str(e):
                        raise
                    release = get_release_by_tag(t['repo'], tag, token)   # tag exists: reuse
                asset = upload_asset(release, zip_path, asset_name, token, uprog, replace=True,
                                     sha256=zip_sha256)
            break
        except Cancelled:
            dp.close()
            if not dialog.yesno("Upload Cancelled", "Upload cancelled. Try again?"):
                shutil.rmtree(WORK_DIR, ignore_errors=True)
                return
        except Exception as e:
            dp.close()
            log(f"Publish failed: {e}", xbmc.LOGWARNING)
            if not dialog.yesno("Publish Failed", f"{e}\n\nTry again?"):
                shutil.rmtree(WORK_DIR, ignore_errors=True)
                return
    dp.close()
    shutil.rmtree(WORK_DIR, ignore_errors=True)

    # This device now runs the version just published; don't prompt it to update to itself.
    if installed_id == t['id']:
        try:
            with open(os.path.join(HOME, 'installed_version.txt'), 'w') as f:
                f.write(f"{t['id']}|{version}")
        except Exception:
            pass

    # Remove older copies of this build (never the new file or the one it replaced)
    removed, cleanup_error = [], None
    try:
        if t['public']:
            removed = cleanup_public_release(t['repo'], t['tag'], token, asset_name, t['file'])
        else:
            removed = cleanup_admin_releases(t['repo'], token, asset_name)
    except Exception as e:
        cleanup_error = str(e)
        log(f"Clean-up of older build files failed: {e}", xbmc.LOGWARNING)
    if removed:
        log(f"Removed older build files: {removed}")
    tidy = (f"\n\nRemoved older copies: {', '.join(removed)}" if removed else "") + \
           ("\n\n(Could not remove older copies this time; they'll be tried again next publish.)"
            if cleanup_error else "")

    if t['public']:
        msg = (f"[B]{t['name']} v{version}[/B] ({size_mb} MB) is uploaded and builds.json is updated.\n\n"
               "Devices will see the update within about 5 minutes.\n\n"
               "On your PC, fetch/pull in GitHub Desktop before editing the repo again." + tidy)
    else:
        msg = (f"[B]{t['name']} v{version}[/B] ({size_mb} MB) is published to your private "
               f"repo as release '{tag}'.\n\nAdmin devices will be offered it on their next check." + tidy)
    dialog.ok("Publish Complete", msg)
