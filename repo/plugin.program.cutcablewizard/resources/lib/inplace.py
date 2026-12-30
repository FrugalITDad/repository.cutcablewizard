"""
Updates a build in place: downloads and replaces only what is different.

A zip ends with an index listing every file's size, checksum (CRC-32) and
position. GitHub can serve any part of a file, so an update:
  1. Downloads only the index of the new build's zip.
  2. Compares it with the files on this device.
  3. Downloads just the parts of the zip holding files that differ, and checks
     every one of them. Until here nothing on the device has been touched.
  4. Writes a journal, then replaces those files one at a time (each switch is
     instant) and removes files that aren't in the new build.

Kodi is never wiped, so the skin, the wizard and everything that didn't change
stay in place the whole time. If Kodi closes during step 4, the service finds
the journal on the next start and finishes the update (see service.py).

The result matches a full install, except that artwork and Kodi's own
databases (watched status, thumbnails, channels) are kept rather than deleted,
and so are the lists in SELF_UPDATING.
"""
import http.client, json, os, re, shutil, struct, urllib.request, zipfile, zlib
import xbmc

from resources.lib import binaries, transfer, updates

HOME     = updates.HOME
ZIP_PATH = os.path.join(HOME, 'build.update')          # holds only the parts downloaded
JOURNAL  = os.path.join(HOME, 'cutcable_update.json')

MAX_ATTEMPTS = 3               # times an interrupted update is tried again at startup
MERGE_GAP    = 256 * 1024      # download small gaps between files rather than ask again
TAIL         = 65536 + 22      # the zip's end record is somewhere in here
SPARE_MB     = 100

WIZARD_DIR = f'addons/{updates.ADDON_ID}/'
# Always taken from the build, whatever is on the device
ALWAYS     = {'userdata/guisettings.xml', 'userdata/advancedsettings.xml', updates.FAVOURITES_REL}
# On the device but never in a build; not removed
KEEP       = ('addons/packages/', 'addons/temp/', 'userdata/Thumbnails/', 'userdata/Database/',
              WIZARD_DIR, f'userdata/addon_data/{updates.ADDON_ID}/')
# Channel lists and guides that these add-ons keep up to date by themselves.
# The device's copy is newer than the build's, holds any servers the user added
# and may be in use, so an update only adds it when it is missing (~28 MB saved).
SELF_UPDATING = re.compile(
    r'^userdata/addon_data/(?:plugin\.video\.madtitansports/(?:file|tele)_iptv\.db'
    r'|script\.module\.jetextractors/[^/]+_data\.db'
    r'|plugin\.video\.loopguide/epg_cache\.json)$')
_DB_SIDE_FILES = ('-wal', '-shm', '-journal')


class NotPossible(Exception):
    """This build can't be updated in place; a full install should be used."""


def log(msg, level=xbmc.LOGINFO):
    xbmc.log(f"[CutCableWizard][Update] {msg}", level)


def _remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def discard():
    """Forgets an update that was being prepared or applied."""
    for path in (JOURNAL, JOURNAL + '.tmp', ZIP_PATH):
        try:
            _remove(path)
        except OSError as e:
            log(f"Could not remove {path}: {e}", xbmc.LOGWARNING)


# ---------------------------------------------------------------------------
# Downloading parts of the zip
# ---------------------------------------------------------------------------
class _RemoteZip:
    def __init__(self, url, headers, progress):
        self.url, self.headers = url, dict(headers)
        self.direct   = None         # where GitHub redirects to; saves a step per part
        self.progress = progress     # progress(note or None) -> False to cancel
        self.monitor  = xbmc.Monitor()
        self.size     = None
        self.received = 0

    def _open(self, start, end):
        headers = dict(self.headers, Range=f'bytes={start}-{end - 1}')
        if self.direct:
            headers.pop('Authorization', None)         # never sent to the storage host
        req  = updates.make_request(self.direct or self.url, headers)
        resp = urllib.request.urlopen(req, context=updates.ssl_context(), timeout=60)
        m = re.match(rf'bytes {start}-\d+/(\d+)$', resp.headers.get('Content-Range', ''))
        if resp.getcode() != 206 or not m:
            resp.close()
            raise NotPossible("the server doesn't support partial downloads")
        size = int(m.group(1))
        if self.size not in (None, size):
            resp.close()
            raise transfer.DownloadError("The build was replaced while downloading. Please try again.")
        self.size = size
        if resp.geturl() != self.url:
            self.direct = resp.geturl()
        return resp

    def fetch(self, start, end, out):
        """Writes bytes start..end of the zip to the same place in `out`."""
        attempt = 0
        while start < end:
            try:
                with self._open(start, end) as resp:
                    out.seek(start)
                    while start < end:
                        chunk = resp.read(min(262144, end - start))
                        if not chunk:
                            raise ConnectionError("connection closed early")
                        out.write(chunk)
                        start += len(chunk)
                        self.received += len(chunk)
                        attempt = 0
                        if not self.progress(None):
                            raise transfer.DownloadCancelled()
            except (OSError, http.client.HTTPException) as e:      # includes HTTPError
                if updates.is_cert_error(e) or getattr(e, 'errno', None) == transfer.errno.ENOSPC:
                    raise
                code = getattr(e, 'code', None)
                if self.direct:
                    self.direct = None                 # that address expires; ask GitHub again
                elif code in transfer.NO_RETRY_HTTP:
                    raise
                if attempt >= len(transfer.RETRY_WAITS):
                    raise transfer.DownloadError("The internet connection kept dropping. "
                                                 "Please try again later.") from e
                wait = transfer.RETRY_WAITS[attempt]
                attempt += 1
                log(f"Part download interrupted ({e}); retry {attempt} in {wait}s", xbmc.LOGWARNING)
                for left in range(wait, 0, -1):
                    if not self.progress(f"Connection lost - retrying in {left}s...") \
                            or self.monitor.waitForAbort(1):
                        raise transfer.DownloadCancelled()

    def fetch_index(self, out):
        self._open(0, 1).close()                       # tells us the zip's size
        out.truncate(self.size)
        start = max(0, self.size - TAIL)
        self.fetch(start, self.size, out)
        out.flush()
        out.seek(start)
        tail = out.read()
        at = tail.rfind(b'PK\x05\x06')
        if at < 0 or len(tail) < at + 22:
            raise NotPossible("the zip's index was not found")
        count, length, offset = struct.unpack('<HII', tail[at + 10:at + 20])
        if count == 0xFFFF or 0xFFFFFFFF in (length, offset) or offset + length > self.size:
            raise NotPossible("the zip uses a format this doesn't support")
        if offset < start:
            self.fetch(offset, start, out)
        out.flush()


def _spans(zf, infos, gap=MERGE_GAP):
    """[(start, end)] of the zip to download for these files, close ones merged."""
    offsets = sorted(i.header_offset for i in zf.infolist())
    after   = dict(zip(offsets, offsets[1:] + [zf.start_dir]))
    spans   = []
    for start in sorted(i.header_offset for i in infos):
        if spans and start - spans[-1][1] <= gap:
            spans[-1][1] = after[start]
        else:
            spans.append([start, after[start]])
    return spans


# ---------------------------------------------------------------------------
# Comparing the new build with this device
# ---------------------------------------------------------------------------
def _path(rel):
    return os.path.join(HOME, *rel.split('/'))


def _same(info, path):
    try:
        if os.path.getsize(path) != info.file_size:
            return False
        crc = 0
        with open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(1048576), b''):
                crc = zlib.crc32(chunk, crc)
        return crc == info.CRC
    except OSError:
        return False


def _local_files():
    for top in ('addons', 'userdata'):
        for root, dirs, files in os.walk(os.path.join(HOME, top)):
            rel = os.path.relpath(root, HOME).replace(os.sep, '/') + '/'
            dirs[:] = [d for d in dirs if not (rel + d + '/').startswith(
                ('userdata/Thumbnails/', 'addons/packages/', 'addons/temp/'))]
            for f in files:
                yield rel + f


def _to_remove(names, untouched):
    """Files on this device that aren't in the new build."""
    lower  = {n.lower(): n for n in names}
    addons = {n.split('/')[1] for n in names if n.startswith('addons/')}
    out = []
    for rel in _local_files():
        if rel in names or rel.startswith(KEEP + untouched):
            continue
        parts = rel.split('/')
        base = re.sub(r'-(?:wal|shm|journal)$', '', rel)
        if SELF_UPDATING.match(base) and (base in names or parts[2] in addons):
            continue                                   # its add-on is still in the build
        if parts[0] == 'addons' and len(parts) > 2 and parts[1] in addons and rel.endswith('.pyc'):
            continue                                   # Python's cache of an add-on still in use
        twin = lower.get(rel.lower())
        if twin and os.path.exists(_path(twin)) and os.path.samefile(_path(twin), _path(rel)):
            continue                                   # same file, only the capitals differ
        out.append(rel)
    return out


def _device_addons(zf, progress):
    """
    Compiled add-ons in the build are for a Fire TV. For other devices, returns
    (add-on ids to leave as they are here, {id: zip with this device's version}).
    """
    base  = os.path.join(HOME, 'addons')
    tags_here, _ = updates.this_platform()
    keep, works = set(), set()
    wrong = binaries.incompatible_in_zip(zf)
    for addon_id, version, _tags in wrong:
        path = os.path.join(base, addon_id)
        tags, _native = updates._read_platform_info(path)
        if tags and tags & tags_here:
            works.add(addon_id)
            if updates._addon_xml_version(path) == version:
                keep.add(addon_id)
    if not wrong:
        return set(), {}
    replacements, failed = binaries.prepare(ZIP_PATH, progress=progress, skip=keep)
    return keep | (works & set(failed)), replacements


def prepare(url, headers, keep_paths, progress):
    """
    Downloads and checks everything the update needs. Changes nothing on the
    device. progress(percent, note) -> False to cancel.
    keep_paths: folders (relative to HOME) with the user's own set-up; files
    already there are left alone.
    Returns {'write': [rel], 'remove': [rel], 'replacements': {id: zip}}.
    """
    discard()
    state = {'pct': 0, 'note': "Checking what has changed...", 'total': 0, 'base': 0}

    def tick(note):
        if state['total']:
            done = remote.received - state['base']
            state['pct']  = min(100, int(done * 100 / state['total']))
            state['note'] = (f"Downloading changes...  {done / 1048576:.1f} of "
                             f"{state['total'] / 1048576:.1f} MB")
        return progress(state['pct'], note or state['note'])

    remote = _RemoteZip(url, headers, tick)
    with open(ZIP_PATH, 'w+b') as out:
        remote.fetch_index(out)
        try:
            zf = zipfile.ZipFile(ZIP_PATH)
        except zipfile.BadZipFile as e:
            raise NotPossible(f"the zip's index could not be read ({e})")
        with zf:
            infos = {i.filename: i for i in zf.infolist() if not i.is_dir()}
            if not infos or any(not n.startswith(('addons/', 'userdata/')) or '\\' in n
                                or '..' in n.split('/') for n in infos):
                raise NotPossible("the zip has files in unexpected places")

            # Needed first: which device the compiled add-ons are for, and the
            # version of the wizard in the build
            native = {n.split('/')[1] for n in infos if n.startswith('addons/')
                      and n.lower().endswith(('.so', '.dll', '.dylib'))}
            first  = [infos[n] for n in (f'addons/{a}/addon.xml' for a in native | {updates.ADDON_ID})
                      if n in infos]
            for start, end in _spans(zf, first):
                remote.fetch(start, end, out)
            out.flush()

            keep_addons, replacements = _device_addons(zf, lambda p, m: progress(p, m))
            untouched = tuple(f'addons/{a}/' for a in keep_addons | set(replacements))
            wizard_xml = infos.get(WIZARD_DIR + 'addon.xml')
            newer_wizard = False
            if wizard_xml:
                m = re.search(r'<addon\b[^>]*\bversion="([^"]+)"', zf.read(wizard_xml).decode('utf-8', 'replace'))
                running = updates._addon_xml_version(_path(WIZARD_DIR.rstrip('/')))
                newer_wizard = bool(m) and updates.is_newer(m.group(1), running)
            keep_paths = tuple(p.rstrip('/') + '/' for p in keep_paths)

            write = []
            for n, (rel, info) in enumerate(infos.items()):
                if n % 100 == 0 and not progress(int(n * 100 / len(infos)),
                                                 "Comparing with this device..."):
                    raise transfer.DownloadCancelled()
                if rel.startswith(untouched) or (rel.startswith(WIZARD_DIR) and not newer_wizard):
                    continue
                if (rel.startswith(keep_paths) or SELF_UPDATING.match(rel)) and os.path.exists(_path(rel)):
                    continue
                if rel in ALWAYS or rel.startswith('userdata/Database/') or not _same(info, _path(rel)):
                    write.append(rel)
            remove = _to_remove(set(infos), untouched + keep_paths)

            chosen = [infos[r] for r in write]
            spans  = _spans(zf, chosen)
            size   = sum(e - s for s, e in spans)
            need   = (size + sum(i.file_size for i in chosen)) / 1048576 + SPARE_MB
            free   = shutil.disk_usage(HOME).free / 1048576
            log(f"{len(write)} of {len(infos)} files differ, {len(remove)} to remove; downloading "
                f"{size / 1048576:.1f} of {remote.size / 1048576:.0f} MB in {len(spans)} parts.")
            if free < need:
                raise transfer.DownloadError(f"This update needs about {need:.0f} MB free and this "
                                             f"device has {free:.0f} MB. Please free up some space.")
            state.update(total=size, base=remote.received)
            for start, end in spans:
                remote.fetch(start, end, out)
            out.flush()
            os.fsync(out.fileno())

    # Check every file (zipfile compares it with its checksum) before starting
    with zipfile.ZipFile(ZIP_PATH) as zf:
        for n, rel in enumerate(write):
            if n % 100 == 0 and not progress(int(n * 100 / len(write)), "Verifying download..."):
                raise transfer.DownloadCancelled()
            try:
                with zf.open(rel) as src:
                    while src.read(1048576):
                        pass
            except (zipfile.BadZipFile, zlib.error, EOFError) as e:
                log(f"Damaged in download: {rel}: {e}", xbmc.LOGWARNING)
                raise transfer.DownloadError("Part of the download was damaged. Please try again.") from e
    return {'write': write, 'remove': remove, 'replacements': replacements}


# ---------------------------------------------------------------------------
# Applying (also used to finish an interrupted update)
# ---------------------------------------------------------------------------
def write_journal(data):
    tmp = JOURNAL + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, JOURNAL)


def read_journal():
    """The interrupted update, or None. Clears one that can't be finished."""
    if not os.path.exists(JOURNAL):
        return None
    try:
        with open(JOURNAL, 'r') as f:
            data = json.load(f)
        if os.path.exists(ZIP_PATH):
            return data
        log("Interrupted update has no download left; clearing it.", xbmc.LOGWARNING)
    except Exception as e:
        log(f"Could not read the update journal: {e}", xbmc.LOGWARNING)
    discard()
    return None


def _replace_file(zf, rel):
    dest = _path(rel)
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    parent = os.path.dirname(dest)
    try:
        os.makedirs(parent, exist_ok=True)
    except (FileExistsError, NotADirectoryError):      # a file is where a folder should be
        while not os.path.lexists(parent):
            parent = os.path.dirname(parent)
        os.remove(parent)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + '.ccnew'
    with zf.open(rel) as src, open(tmp, 'wb') as dst:
        shutil.copyfileobj(src, dst, 1048576)
    if rel.endswith('.db'):                            # leftovers of the old database
        for ext in _DB_SIDE_FILES:
            try:
                _remove(dest + ext)
            except PermissionError:                    # in use (Windows): empty it instead
                if ext != '-shm':                      # rebuilt from the others
                    open(dest + ext, 'wb').close()
    try:
        os.replace(tmp, dest)
    except PermissionError:
        # Windows and Xbox don't allow a file that is open to be switched, and
        # Kodi keeps its add-on database open. Writing into the file is allowed.
        with open(tmp, 'rb') as src, open(dest, 'r+b') as dst:
            shutil.copyfileobj(src, dst, 1048576)
            dst.truncate()
            dst.flush()
            os.fsync(dst.fileno())
        _remove(tmp)


def _prune_empty(removed):
    for folder in sorted({r.rsplit('/', 1)[0] for r in removed}, key=len, reverse=True):
        while folder.count('/') >= 1:
            try:
                os.rmdir(_path(folder))
            except OSError:
                break                                  # not empty, or already gone
            folder = folder.rsplit('/', 1)[0]


def apply(journal, progress):
    """
    Carries out the journal. Safe to run again from the start at any point.
    progress(percent, note). Raises on a problem; the journal is then kept.
    """
    # Kodi's own settings and databases go last
    order = sorted(journal['write'], key=lambda r: (r == 'userdata/guisettings.xml',
                                                    r.startswith('userdata/Database/'), r))
    with zipfile.ZipFile(ZIP_PATH) as zf:
        for n, rel in enumerate(order):
            if n % 25 == 0:
                progress(int(n * 90 / len(order)), "Updating files...")
            _replace_file(zf, rel)

    progress(90, "Removing files no longer used...")
    for rel in journal['remove']:
        try:
            _remove(_path(rel))
        except OSError as e:
            log(f"Could not remove {rel}: {e}", xbmc.LOGWARNING)
    _prune_empty(journal['remove'])

    ready = {a: z for a, z in journal['replacements'].items() if os.path.exists(z)}
    if ready:
        progress(95, "Installing add-ons for this device...")
        binaries.install(ready)

    progress(97, "Finishing...")
    updates.clear_state_files()
    updates.finish_install(progress=lambda note: progress(97, note), **journal['finish'])
    discard()
