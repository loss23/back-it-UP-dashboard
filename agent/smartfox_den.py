#!/usr/bin/env python3
"""
SmartFox Den by SmartFox Solutions - a small file-level backup agent. Python 3.8+. The tray icon needs
"pip install pystray"; everything else works without any packages.

    python smartfox-den.py                            open the window (closing it leaves it in the tray)
    python smartfox-den.py run --dest E:\\             back up every internal drive to E:\\
    python smartfox-den.py run --dest E:\\ --dry-run   show what would be copied
    python smartfox-den.py run                        back up again with the saved settings
    python smartfox-den.py restore --dest E:\\ --to C:\\Restored [--only C/Users/me]
    python smartfox-den.py schedule 20:00             back up every day (schedule off = stop)
    python smartfox-den.py connect ADDRESS CODE       connect this PC to the web dashboard
    python smartfox-den.py test-alert                 send a test to the alerts set up in the window

What ends up in the destination:

    PC-Backup-<computer>/
        latest/C/Users/...            plain copy of your files as of the last backup
        history/<date_time>/C/...     older versions, and files you have since deleted
        logs/<date_time>.log          what happened, including every skipped file

or, with --single, everything in one compressed and encrypted file, <computer>.den (see den_file.py).

Exit codes: 0 = everything copied, 1 = finished but some files were skipped, 2 = failed.
"""
import argparse
import base64
import contextlib
import datetime as dt
import errno
import fnmatch
import hashlib
import json
import math
import os
import platform
import random
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import types

import den_file
import den_update

WINDOWS = os.name == "nt"
MAC = sys.platform == "darwin"
PREFIX = "PC-Backup-"
MARKER = "pcbackup.json"
STAMP = "%Y-%m-%d_%H%M%S"
CHUNK = 4 * 1024 * 1024
SPARE_BYTES = 500 * 1024 * 1024       # always leave this much free on the destination
MTIME_SLACK = 2.0                     # FAT/exFAT drives store times in 2-second steps
APP = "SmartFox Den"
VERSION = "1.5.0"
COMPANY = "SmartFox Solutions"
PLACE = "Decatur, Alabama"
PHONE, EMAIL, SITE = "256-301-9993", "support@smartfox.us", "smartfox.us"
LOGO = "logo.png"                 # put the company logo beside the app under this name
TASK_NAME = "PC Backup"           # folder and task names predate the app name; keep them

USER_DIR = os.path.join(os.path.expanduser("~"), ".pcbackup")


def data_folder():
    """Where an installed copy keeps its settings for the whole PC, or None for a copy run by hand."""
    if not WINDOWS:
        return None if getattr(sys, "frozen", False) else os.environ.get("DEN_TEST_DATA")
    if not getattr(sys, "frozen", False):
        return os.environ.get("DEN_TEST_DATA")     # only for tests; the built program ignores it
    if not os.path.isfile(os.path.join(os.path.dirname(os.path.dirname(sys.executable)), "installed.txt")):
        return None
    import winreg                                  # not the environment, which any program can change
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders") as key:
        return os.path.join(winreg.QueryValueEx(key, "Common AppData")[0], "SmartFox Den")


DATA = data_folder()
INSTALLED = bool(DATA)                # installed: a Windows service does the backups
HOME_DIR = DATA or USER_DIR           # in an installed copy everyone can read this, administrators can write
PRIVATE = os.path.join(DATA, "private") if DATA else USER_DIR      # administrators only
INBOX = os.path.join(DATA or USER_DIR, "inbox")                    # anyone may drop a request here
STATUS = os.path.join(HOME_DIR, "status.json")
SETTINGS = os.path.join(HOME_DIR, "settings.json")
LAST_RUN = os.path.join(HOME_DIR, "last_run.json")
FILE_NOTES = os.path.join(PRIVATE, "one-file")                     # logs and lists for a backup in one file
FILE_LOCK = os.path.join(PRIVATE, "file_key.json")                 # its key, so backups need no password

# A pattern with a slash matches a full path; one without matches any file or folder name.
if WINDOWS:
    ALWAYS_SKIP = ["$Recycle.Bin", "System Volume Information", "pagefile.sys", "hiberfil.sys",
                   "swapfile.sys", "DumpStack.log.tmp", "?:\\Windows\\Temp",
                   "?:\\Users\\*\\AppData\\Local\\Temp"]
elif MAC:
    ALWAYS_SKIP = ["/dev", "/Volumes", "/System", "/private/var/vm", "/private/tmp",
                   "/private/var/folders", ".Trashes", ".Spotlight-V100", ".fseventsd"]
else:
    ALWAYS_SKIP = ["/proc", "/sys", "/dev", "/run", "/tmp", "/var/tmp", "/mnt", "/media",
                   "/swapfile", "/swap.img", "lost+found"]


# Stops the whole run. Problems with single files are logged and skipped instead.
BackupError = den_file.FileProblem


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- paths and drives

def long_path(path):
    """Absolute path. On Windows, in the form that allows more than 260 characters."""
    path = os.path.abspath(path)
    if WINDOWS and not path.startswith("\\\\?\\"):
        path = "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path
    return path


def show(path):
    """The path as a person would write it."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    return path[4:] if path.startswith("\\\\?\\") else path


def mirror_name(source):
    """Where a source lives under latest/: C:\\Users -> C/Users, /home -> root/home."""
    path = show(long_path(source))
    if WINDOWS:
        drive, rest = os.path.splitdrive(path)
        top = os.path.join("UNC", drive.strip("\\")) if drive.startswith("\\\\") else drive[0].upper()
    else:
        top, rest = "root", path
    return os.path.join(top, rest.strip("\\/")) if rest.strip("\\/") else top


def contains(parent, child):
    parent, child = (os.path.normcase(os.path.realpath(p)) for p in (parent, child))
    try:
        return os.path.commonpath([parent, child]) == parent
    except ValueError:                # different drives
        return False


def internal_drives():
    if not WINDOWS:
        return ["/"]
    import ctypes
    kernel = ctypes.windll.kernel32
    mask = kernel.GetLogicalDrives()
    drives = [chr(65 + i) + ":\\" for i in range(26) if mask >> i & 1]
    return [d for d in drives if kernel.GetDriveTypeW(d) == 3 and os.path.isdir(d)]


def default_sources(dest):
    """Every internal drive except the one holding the backup. The system drive always stays."""
    system = os.environ.get("SystemDrive", "C:").upper() + "\\" if WINDOWS else "/"
    return [d for d in internal_drives() if d == system or not dest or not contains(d, dest)]


def backup_root(dest):
    """Accept the chosen location, or the PC-Backup-... folder inside it."""
    if os.path.isfile(os.path.join(dest, MARKER)):
        return long_path(dest)
    host = re.sub(r"[^A-Za-z0-9._-]", "_", platform.node() or "computer")
    return long_path(os.path.join(dest, PREFIX + host))


def in_one_file(place):
    return str(place or "").lower().endswith(den_file.SUFFIX)


def den_path(dest):
    """The backup file of this PC in a folder, or the file itself."""
    if in_one_file(dest):
        return long_path(dest)
    return long_path(os.path.join(dest, os.path.basename(backup_root(os.path.join(dest, "x")))[len(PREFIX):] + den_file.SUFFIX))


def place_of(cfg):
    """Where the backup is: a .den file, or the folder that PC-Backup-... is in."""
    dest = cfg.get("dest") or ""
    return show(den_path(dest)) if dest and cfg.get("single") else dest


def notes_of(place):
    """The folder with the logs and warnings of a backup."""
    return FILE_NOTES if in_one_file(place) else backup_root(place)


def is_admin():
    if WINDOWS:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    return os.geteuid() == 0


def human(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


# ---------------------------------------------------------------- small helpers

def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = f"{path}.{os.getpid()}.{threading.get_ident()}.new"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    for tries in range(10):
        try:
            os.replace(temp, path)
            return
        except PermissionError:       # Windows: someone is reading it this very moment
            if tries == 9:
                with contextlib.suppress(OSError):
                    os.remove(temp)
                raise
            time.sleep(0.05)


LOCK_DIR = PRIVATE if INSTALLED and is_admin() else USER_DIR


def lock_file(handle):
    """Raises OSError if another process holds the lock."""
    if WINDOWS:
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextlib.contextmanager
def single_run():
    """Only one backup or restore at a time. The OS drops the lock even after a crash."""
    os.makedirs(LOCK_DIR, exist_ok=True)
    handle = open(os.path.join(LOCK_DIR, "lock"), "a+")
    try:
        for tries in range(5):        # engine_busy() may be holding it for an instant
            try:
                lock_file(handle)
                break
            except OSError:
                if tries == 4:
                    raise BackupError("Another backup or restore is already running.")
                time.sleep(0.2)
        yield
    finally:
        handle.close()


def engine_busy():
    """True while any copy of this program is backing up or restoring."""
    os.makedirs(LOCK_DIR, exist_ok=True)
    with open(os.path.join(LOCK_DIR, "lock"), "a+") as handle:
        try:
            lock_file(handle)
        except OSError:
            return True
    return False


@contextlib.contextmanager
def stay_awake():
    """Stop Windows going to sleep halfway through."""
    if not WINDOWS:
        yield
        return
    import ctypes
    set_state = ctypes.windll.kernel32.SetThreadExecutionState
    set_state(ctypes.c_uint(0x80000001))
    try:
        yield
    finally:
        set_state(ctypes.c_uint(0x80000000))


# ---------------------------------------------------------------- files in use

class Snapshots:
    """Windows volume snapshots, so files that are open (Outlook, databases) are copied too."""
    NOTE = os.path.join(PRIVATE, "snapshots.json")

    def __init__(self, log):
        self.log, self.made = log, {}

    @staticmethod
    def possible():
        return WINDOWS and is_admin()

    @classmethod
    def forget_old(cls):
        """Remove ones a crash or power cut left behind. Only ever our own."""
        left = load_json(cls.NOTE).get("ids", [])
        for name in left:
            with contextlib.suppress(BackupError, OSError):
                cls._remove(name)
        if left:
            save_json(cls.NOTE, {"ids": []})

    @staticmethod
    def _remove(name):
        if re.fullmatch(r"\{[0-9A-Fa-f-]{36}\}", name):
            powershell(f"Get-CimInstance Win32_ShadowCopy -Filter \"ID='{name}'\" | Remove-CimInstance")

    @classmethod
    def _ask(cls, script):
        """Make a snapshot. If Windows stalls after making it, do not leave it lying around."""
        try:
            return powershell(script).split("\n", 1)[1]
        except IndexError:
            raise BackupError("Windows gave no answer")
        except BackupError as exc:
            for name in re.findall(r"\{[0-9A-Fa-f-]{36}\}", getattr(exc, "output", "")):
                with contextlib.suppress(BackupError, OSError):
                    cls._remove(name)
            raise

    def of(self, source):
        """Where to read a source folder from, or None to read it directly."""
        drive, rest = os.path.splitdrive(os.path.abspath(source))
        if not self.possible() or not re.fullmatch(r"[A-Za-z]:", drive):
            return None
        drive = drive.upper()
        if drive not in self.made:
            self.made[drive] = None
            try:
                answer = json.loads(self._ask(
                    f"$r = Invoke-CimMethod -ClassName Win32_ShadowCopy -MethodName Create "
                    f"-Arguments @{{Volume='{drive}\\'; Context='ClientAccessible'}}\n"
                    "if ($r.ReturnValue -ne 0) { throw \"code $($r.ReturnValue)\" }\n"
                    "[Console]::Out.WriteLine($r.ShadowID); [Console]::Out.Flush()\n"
                    "Get-CimInstance Win32_ShadowCopy -Filter \"ID='$($r.ShadowID)'\" | "
                    "Select-Object ID, DeviceObject | ConvertTo-Json -Compress"))
                self.made[drive] = answer["ID"], answer["DeviceObject"] + "\\"
                save_json(self.NOTE, {"ids": [m[0] for m in self.made.values() if m]})
            except (BackupError, OSError, ValueError, KeyError) as exc:
                self.log(f"Note: no snapshot of {drive} ({exc}), so files that are open there are skipped.")
        made = self.made[drive]
        return made and (made[1] + rest.strip("\\/"), made[1], drive + "\\")

    def close(self):
        for made in self.made.values():
            if made:
                with contextlib.suppress(BackupError, OSError):
                    self._remove(made[0])
        with contextlib.suppress(OSError):
            if self.made:
                save_json(self.NOTE, {"ids": []})


# ---------------------------------------------------------------- unusual changes

# Programs change files here all the time, so only people's own files are watched.
if WINDOWS:
    NOT_PERSONAL = re.compile(r"^.:\\(Windows|Program Files|Program Files \(x86\)|ProgramData)(\\|$)|\\AppData(\\|$)", re.I)
else:
    NOT_PERSONAL = re.compile(r"^/(usr|var|etc|opt|lib|boot|System|Library)(/|$)")


class ChangeWatch:
    """Spots what ransomware does: a large share of files rewritten, gone or renamed at once."""
    FEW, SHARE, RENAMED = 200, 0.30, 50

    def __init__(self):
        self.known = self.changed = self.renamed = 0

    def folder(self, path, old, found, present, same):
        if NOT_PERSONAL.search(path):
            return
        names = {os.path.normcase(n): info for n, info in found.items()}
        for key, item in old.items():
            if item[1]:
                continue
            self.known += 1
            if key not in present:
                self.changed += 1
                # report.docx gone and report.docx.locked in its place
                self.renamed += any(n.startswith(key + ".") for n in names)
            elif key in names and not same(item, names[key]):
                self.changed += 1

    def verdict(self):
        if self.renamed >= self.RENAMED:
            return (f"{self.renamed:,} files were replaced by renamed copies since the last backup, "
                    "which is what ransomware does")
        if self.changed >= self.FEW and self.changed >= self.known * self.SHARE:
            return (f"{self.changed:,} of {self.known:,} personal files were changed or removed "
                    "since the last backup")
        return ""


# ---------------------------------------------------------------- the engine

class Job:
    """Shared by backup and restore: walking folders, copying, counting, logging."""

    def __init__(self, excludes=(), verify=False, log=print, progress=None, cancel=None):
        self.patterns = [os.path.normcase(p.strip().rstrip("\\/")) for p in excludes
                         if p.strip().rstrip("\\/")]
        self.verify = verify
        self._log = log
        self._progress = progress or (lambda done, total, text: None)
        self._last_tick = 0.0
        self.cancel = cancel or threading.Event()
        self.logfile = None
        self.done_bytes = self.total_bytes = 0
        self.copied = self.unchanged = self.archived = 0
        self.links = self.online_only = self.errors = 0
        self.quiet = False            # the first pass only counts
        self.aliases = []             # (snapshot folder, the real folder it shows)
        self.opener = open            # a backup in one file brings its own

    def real(self, path):
        """The path as the person knows it, also when it was read from a snapshot."""
        for snapshot, folder in self.aliases:
            if path.startswith(snapshot):
                return folder + path[len(snapshot):]
        return show(path)

    def log(self, text, screen=True):
        if self.logfile:
            self.logfile.write(text.encode("utf-8", "replace").decode("utf-8") + "\n")
        if screen:
            self._log(text.encode("utf-8", "replace").decode("utf-8"))

    def problem(self, path, exc):
        if self.quiet:
            return
        self.errors += 1
        reason = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
        self.log(f"SKIPPED {self.real(path)}: {reason}", screen=self.errors <= 20)
        if self.errors == 20:
            self.log("(more skipped files - the rest are listed in the log file only)")

    def check_cancel(self):
        if self.cancel.is_set():
            raise Cancelled()

    def tick(self, text):
        now = time.monotonic()
        if now - self._last_tick > 0.2:
            self._last_tick = now
            self._progress(self.done_bytes, self.total_bytes, text)

    def excluded(self, entry):
        name = os.path.normcase(entry.name)
        path = os.path.normcase(self.real(entry.path))
        for pattern in self.patterns:
            if fnmatch.fnmatchcase(path if os.sep in pattern else name, pattern):
                return True
        # Never back up a backup.
        if name.endswith((".den", ".den.new")):
            with contextlib.suppress(OSError), open(entry.path, "rb") as f:
                return f.read(8) == den_file.MAGIC
        return entry.name.startswith(PREFIX) and os.path.isfile(os.path.join(entry.path, MARKER))

    def walk(self, top):
        """Yield (relative folder, {file: stat}, names still on this PC) for each folder.

        Folders that cannot be read are logged and not yielded, so the copies already
        in the backup are left alone instead of being mistaken for deleted files.
        """
        stack = [""]
        while stack:
            self.check_cancel()
            rel = stack.pop()
            folder = os.path.join(top, rel) if rel else top
            try:
                with os.scandir(folder) as it:
                    entries = list(it)
            except OSError as exc:
                self.problem(folder, exc)
                continue
            files, present, subdirs = {}, set(), []
            for entry in entries:
                if self.excluded(entry):
                    continue
                key = os.path.normcase(entry.name)
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    present.add(key)
                    self.problem(entry.path, exc)
                    continue
                # Links and junctions are not followed: they can loop, and whatever
                # they point to on this PC is backed up where it really is.
                # (OneDrive folders carry other reparse tags and must not be skipped.)
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) in (
                        0xA000000C, 0xA0000003):
                    self.links += not self.quiet
                elif stat.S_ISDIR(info.st_mode):
                    present.add(key)
                    subdirs.append(os.path.join(rel, entry.name))
                elif stat.S_ISREG(info.st_mode):
                    present.add(key)
                    # Online-only OneDrive/Dropbox files: reading them would download them.
                    if getattr(info, "st_file_attributes", 0) & 0x00441000:
                        if not self.quiet:
                            self.online_only += 1
                            self.log(f"ONLINE-ONLY {self.real(entry.path)}", screen=False)
                    else:
                        files[entry.name] = info
            yield rel, files, present
            stack.extend(reversed(subdirs))

    @staticmethod
    def listing(folder):
        """{normalised name: (real name, is folder, size, mtime)}; empty if not there."""
        found = {}
        try:
            with os.scandir(folder) as it:
                for entry in it:
                    info = entry.stat(follow_symlinks=False)
                    found[os.path.normcase(entry.name)] = (
                        entry.name, stat.S_ISDIR(info.st_mode), info.st_size, info.st_mtime)
        except (FileNotFoundError, NotADirectoryError):
            pass
        return found

    @staticmethod
    def same(old, info):
        return (old is not None and not old[1] and old[2] == info.st_size
                and abs(old[3] - info.st_mtime) <= MTIME_SLACK)

    def copy(self, src, temp, info):
        """Copy into a temporary file, so a half-written copy never replaces a good one."""
        digest = hashlib.sha256() if self.verify else None
        started_at = self.done_bytes
        try:
            with self.opener(src, "rb") as fin, open(temp, "wb") as fout:
                while True:
                    self.check_cancel()
                    block = fin.read(CHUNK)
                    if not block:
                        break
                    fout.write(block)
                    if digest:
                        digest.update(block)
                    self.done_bytes += len(block)
                    self.tick(self.real(src))
                if digest:
                    fout.flush()
                    os.fsync(fout.fileno())
            if digest:
                check = hashlib.sha256()
                with open(temp, "rb") as f:
                    for block in iter(lambda: f.read(CHUNK), b""):
                        self.check_cancel()
                        check.update(block)
                if check.digest() != digest.digest():
                    raise OSError("the copy did not match the original")
            # The time is from before the copy, so a file edited meanwhile is redone next run.
            os.utime(temp, ns=(info.st_atime_ns, info.st_mtime_ns))
            if not WINDOWS:
                with contextlib.suppress(OSError):     # e.g. exFAT has no permissions
                    os.chmod(temp, stat.S_IMODE(info.st_mode) & 0o777)
        except BaseException:
            self.done_bytes = started_at
            raise

    def stop_if_fatal(self, exc, root):
        if getattr(exc, "errno", None) == errno.ENOSPC:
            raise BackupError("The destination is full.")
        if not os.path.isdir(root):
            raise BackupError("The destination disappeared. Was the drive unplugged?")


HOLD = "hold.json"
CALM_DAYS = 7                         # after "this was expected", wait this long before cleaning up


def hold_history(root, why):
    """Stop deleting old versions: after an attack they may be the only good ones."""
    with contextlib.suppress(OSError):
        save_json(os.path.join(root, HOLD), {"since": time.time(), "why": why, "cleared": None})


def history_held(root):
    hold = load_json(os.path.join(root, HOLD))
    return bool(hold) and (not hold.get("cleared") or time.time() - hold["cleared"] < CALM_DAYS * 86400)


def open_hold(root):
    """The warning nobody has answered yet, or {}."""
    hold = load_json(os.path.join(root, HOLD))
    return {} if hold.get("cleared") else hold


def clear_hold(root):
    hold = open_hold(root)
    if not hold:
        raise BackupError("There is no warning to clear.")
    save_json(os.path.join(root, HOLD), {**hold, "cleared": time.time()})


class Backup(Job):
    def __init__(self, dest, sources=None, keep_days=30, dry_run=False, excludes=(), **kw):
        super().__init__(list(ALWAYS_SKIP) + list(excludes), **kw)
        if not dest:
            raise BackupError("Choose where the backup should go first.")
        if not os.path.isdir(dest):
            raise BackupError(f"Cannot find {dest}. Is the drive connected?")
        self.dest = dest
        self.root = self._notes()
        self.shown = self._shown()
        self.latest = os.path.join(self.root, "latest")
        self.temp = os.path.join(self.root, "partial.tmp")
        self.keep_days = keep_days
        self.dry_run = dry_run
        self.stamp = dt.datetime.now().strftime(STAMP)
        self.alarm = ""               # set when the changes look like ransomware
        self.snapshots = Snapshots(self.log)
        self.history = os.path.join(self.root, "history", self.stamp)

        self.sources, self.missing = [], []
        for source in sorted(set(sources or default_sources(dest)), key=len):
            if not os.path.isdir(source):
                self.missing.append(source)
                continue
            if contains(self.shown, source):
                raise BackupError(f"{source} is inside the backup itself.")
            if not any(contains(s, source) for s in self.sources):
                self.sources.append(source)
        if not self.sources:
            raise BackupError(f"Cannot find {', '.join(self.missing)}, which is set to be backed up.")

    # What differs between a folder of plain files and one file (see FileBackup).

    def _notes(self):
        return backup_root(self.dest)

    def _shown(self):
        return show(self.root)

    def _place(self):
        return self.root if os.path.isdir(self.root) else os.path.dirname(self.root)

    def _old(self, source, rel):
        return self.listing(os.path.join(self.latest, mirror_name(source), rel))

    def _short(self, free):
        return self.total_bytes + SPARE_BYTES - free

    def _store(self, top, source):
        self._mirror(top, os.path.join(self.latest, mirror_name(source)), mirror_name(source))

    def _prepare(self):
        marker = load_json(os.path.join(self.root, MARKER)) or {"pruned": ""}
        if INSTALLED and WINDOWS and not marker.get("closed") and not share_of(show(self.root)):
            # The service copies everyone's files, so only administrators may open the backup.
            # This also keeps ransomware run by an ordinary user away from it.
            code, _ = tool("icacls.exe", show(self.root), "/inheritance:r", "/grant:r",
                           f"{SYSTEM}:(OI)(CI)F", f"{ADMINS}:(OI)(CI)F", "/Q")
            marker["closed"] = not code
        save_json(os.path.join(self.root, MARKER),
                  {**marker, "computer": platform.node(), "version": 1})

    def run(self):
        with single_run(), stay_awake():
            if self.dry_run:
                return self._run()
            try:
                os.makedirs(os.path.join(self.root, "logs"), exist_ok=True)
                self._prepare()
                self.logfile = open(os.path.join(self.root, "logs", self.stamp + ".log"),
                                    "w", encoding="utf-8")
            except OSError as exc:
                raise BackupError(f"Cannot write to the destination: {exc.strerror or exc}")
            outcome = "failed"
            try:
                result = self._run()
                outcome = "ok" if result == 0 else "finished, some files skipped"
                return result
            except Cancelled:
                outcome = "cancelled"
                raise
            except Exception as exc:
                self.log(f"FAILED: {exc}", screen=False)
                raise
            finally:
                self.snapshots.close()
                with contextlib.suppress(OSError):
                    self.logfile.close()
                self.logfile = None
                with contextlib.suppress(OSError):
                    os.remove(self.temp)
                with contextlib.suppress(OSError):
                    save_json(LAST_RUN, {
                        "when": dt.datetime.now().isoformat(" ", "minutes"), "result": outcome,
                        "copied": self.copied, "skipped": self.errors, "dest": self.shown,
                        "alarm": self.alarm})

    def _run(self):
        self.log("Backing up " + ", ".join(self.sources) + " to " + self.shown)
        for source in self.missing:    # one unplugged drive should not stop the others
            self.problem(source, OSError("not connected; its existing backup was kept"))
        for drive in internal_drives():
            if not any(contains(s, drive) or contains(drive, s) for s in self.sources):
                self.log(f"Note: {drive} is not included.")
        if os.stat(self._place()).st_dev \
                in [os.stat(s).st_dev for s in self.sources]:
            self.log("WARNING: the backup is on the same drive as the files. "
                     "If that drive fails, both are lost.")
        if not is_admin():
            self.log("Note: not running as administrator, so other users' files and some "
                     "system files will be skipped.")

        tops = {}
        for source in self.sources:
            copy = None if self.dry_run else self.snapshots.of(source)
            tops[source] = copy[0] if copy else long_path(source)
            if copy and copy[1:] not in self.aliases:
                self.aliases.append(copy[1:])
        if self.aliases:
            self.log("Using a snapshot, so files that are open are included.")

        self.log("Looking for new and changed files...")
        self.quiet = True
        files = changed = 0
        watch = ChangeWatch()
        for source in self.sources:
            top = tops[source]
            for rel, found, present in self.walk(top):
                try:
                    old = self._old(source, rel)
                except OSError:
                    old = {}
                files += len(found)
                if old and (rel or present):
                    watch.folder(self.real(os.path.join(top, rel)), old, found, present, self.same)
                for name, info in found.items():
                    if not self.same(old.get(os.path.normcase(name)), info):
                        changed += 1
                        self.total_bytes += info.st_size
                self._scan_tick(files)
        self.quiet = False

        free = shutil.disk_usage(self._place()).free
        self.log(f"{files:,} files found, {changed:,} to copy ({human(self.total_bytes)}). "
                 f"{human(free)} free.")
        short = self._short(free)
        if short > 0:
            self.alarm = watch.verdict()
            if self.alarm and not self.dry_run:
                hold_history(self.root, self.alarm)
                raise BackupError(f"Unusual changes: {self.alarm}. There was no room for a new copy, "
                                  "so the backup was left as it was.")
            raise BackupError(f"Not enough space: free up {human(short)} on the destination, "
                              "or exclude some folders. Nothing was changed.")
        if self.dry_run:
            self.log("Dry run: nothing was copied.")
            return 0
        self.alarm = watch.verdict()
        if self.alarm:
            self.log(f"WARNING: unusual changes. {self.alarm}. Older versions are being kept until "
                     "someone confirms this was expected.")
            hold_history(self.root, self.alarm)

        for source in self.sources:
            self._store(tops[source], source)
        self._prune()
        self._progress(1, 1, "Done")
        self.log(f"Done. {self.copied:,} copied ({human(self.done_bytes)}), "
                 f"{self.unchanged:,} unchanged, {self.archived:,} old items moved to history, "
                 f"{self.errors:,} skipped.")
        if self.online_only:
            self.log(f"{self.online_only:,} online-only cloud files are NOT in this backup "
                     "(listed in the log).")
        if self.links:
            self.log(f"{self.links:,} links/shortcut folders were not followed.", screen=False)
        return 1 if self.errors else 0

    def _scan_tick(self, files):
        now = time.monotonic()
        if now - self._last_tick > 0.2:
            self._last_tick = now
            self._progress(0, 0, f"Scanning... {files:,} files")

    def _mirror(self, top, mirror, label):
        for rel, files, present in self.walk(top):
            folder = os.path.join(mirror, rel) if rel else mirror
            where = os.path.join(label, rel) if rel else label
            try:
                old = self.listing(folder)
                if not rel and not present and old:
                    # Looks like an unmounted drive, not like someone deleted everything.
                    self.problem(top, OSError("it is empty now; kept the existing backup"))
                    continue
                os.makedirs(folder, exist_ok=True)
            except OSError as exc:
                self.stop_if_fatal(exc, self.root)
                self.problem(os.path.join(top, rel), exc)
                continue

            for key, item in old.items():
                if key not in present:
                    try:
                        self._archive(os.path.join(folder, item[0]), os.path.join(where, item[0]))
                    except OSError as exc:
                        self.stop_if_fatal(exc, self.root)
                        self.problem(os.path.join(folder, item[0]), exc)

            for name, info in files.items():
                self.check_cancel()
                before = old.get(os.path.normcase(name))
                if self.same(before, info):
                    self.unchanged += 1
                    continue
                src, target = os.path.join(top, rel, name), os.path.join(folder, name)
                try:
                    if before is None and os.path.lexists(target):
                        raise OSError("another file with the same name in different "
                                      "upper/lower case is already there")
                    self.copy(src, self.temp, info)
                    if before:
                        self._archive(os.path.join(folder, before[0]),
                                      os.path.join(where, before[0]))
                    os.replace(self.temp, target)
                    self.copied += 1
                except OSError as exc:
                    self.stop_if_fatal(exc, self.root)
                    self.problem(src, exc)

            # A folder that used to be a file needs the old file out of the way first.
            for key in present:
                item = old.get(key)
                if item and not item[1] and key not in {os.path.normcase(n) for n in files} \
                        and os.path.isdir(os.path.join(top, rel, item[0])):
                    with contextlib.suppress(OSError):
                        self._archive(os.path.join(folder, item[0]), os.path.join(where, item[0]))

    def _archive(self, path, rel):
        """Nothing in the backup is overwritten or deleted directly; it goes to history."""
        target = os.path.join(self.history, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        unique, n = target, 1
        while os.path.lexists(unique):
            n += 1
            unique = f"{target}.{n}"
        os.rename(path, unique)
        self.archived += 1

    def _prune(self):
        """Delete history older than keep_days. 0 keeps everything."""
        base = os.path.join(self.root, "history")
        if history_held(self.root):
            self.log("Older versions are not being cleaned up, because of the unusual changes.")
            return
        if self.keep_days <= 0 or not os.path.isdir(base):
            return
        limit = dt.datetime.now() - dt.timedelta(days=self.keep_days)

        def force(func, path, _):
            with contextlib.suppress(OSError):
                os.chmod(path, stat.S_IRWXU)
                func(path)

        for name in os.listdir(base):
            try:
                old = dt.datetime.strptime(name, STAMP) < limit
            except ValueError:
                continue
            if old:
                self.log(f"Removing history from {name} (older than {self.keep_days} days)")
                marker = os.path.join(self.root, MARKER)
                if name > (load_json(marker).get("pruned") or ""):     # no going back to before this one
                    save_json(marker, {**load_json(marker), "pruned": name})
                shutil.rmtree(os.path.join(base, name), onerror=force)


# ---------------------------------------------------------------- everything in one file

def load_lock():
    """(lock, key) of this PC's backup file, or (None, None) when no password has been set."""
    saved = load_json(FILE_LOCK)
    try:
        key = base64.b64decode(saved["key"])
        return saved["lock"], dpapi(key, False) if WINDOWS else key
    except (KeyError, TypeError, OSError, ValueError):
        return None, None


def save_lock(lock, key):
    save_json(FILE_LOCK, {"lock": lock, "key": base64.b64encode(dpapi(key, True) if WINDOWS else key).decode()})
    if not WINDOWS:
        os.chmod(FILE_LOCK, 0o600)


def key_of(path, password=None):
    """The key of a backup file: with its password, or as saved on this PC."""
    try:
        lock = den_file.read_lock(path)
    except FileNotFoundError:
        raise BackupError(f"No backup found in {show(path)}.")
    except OSError as exc:
        raise BackupError(f"Cannot open {show(path)}: {exc.strerror or exc}")
    if password is not None:
        return den_file.unlock(lock, password)
    saved, key = load_lock()
    if not saved or saved["id"] != lock["id"]:
        raise den_file.WrongPassword("This backup file needs its password.")
    return key


class FileBackup(Backup):
    """The same backup, kept in one compressed and encrypted file."""
    SAVE_EVERY = 600                  # seconds; what an interrupted backup can lose

    def __init__(self, *args, **kw):
        self.den, self.ids = None, {}
        super().__init__(*args, **kw)
        self.lock, self.key = load_lock()
        if not self.lock:
            raise BackupError("The backup file has no password yet. Open SmartFox Den on this PC, press Change settings, and then "
                              "Back up now.")

    def _notes(self):
        return FILE_NOTES

    def _shown(self):
        return show(den_path(self.dest))

    def _place(self):
        return os.path.dirname(den_path(self.dest))

    def _prepare(self):
        pass

    def _short(self, free):           # how well it compresses is only known afterwards
        return SPARE_BYTES - free

    def _run(self):
        if self.dry_run:
            return super()._run()
        path = den_path(self.dest)
        fresh = not os.path.exists(path)
        try:
            self.den = den_file.Writer(path, self.lock, self.key, os.path.join(FILE_NOTES, "write.db"), self.stamp,
                                       self.verify, SPARE_BYTES)
            self.stamp = self.den.stamp        # moved on if an earlier backup already has this time
        except OSError as exc:
            raise BackupError(f"Cannot open {show(path)}: {exc.strerror or exc}")
        if fresh and INSTALLED and WINDOWS and not share_of(show(path)):
            tool("icacls.exe", show(path), "/inheritance:r", "/grant:r", f"{SYSTEM}:F", f"{ADMINS}:F", "/Q")
        self.save_at = time.monotonic() + self.SAVE_EVERY
        try:
            return super()._run()
        except (Cancelled, BackupError):
            with contextlib.suppress(BackupError, OSError, sqlite3.Error):
                self.den.save()       # the next backup goes on from here
            raise
        finally:
            self.den.close()
            self.den = None

    def _folder(self, source, rel, make=False):
        """The id of a folder in the backup, or None. Folders come after the ones they are in."""
        place = mirror_name(source) + (os.sep + rel if rel else "")
        if place in self.ids:
            return self.ids[place]
        up, _, name = place.rpartition(os.sep)
        parent = den_file.TOP
        if rel:
            parent = self._folder(source, os.path.dirname(rel), make)
        elif up:
            for part in up.split(os.sep):
                parent = parent if parent is None else self._step(parent, part, make)
        found = None if parent is None else self._step(parent, name, make)
        if found is not None:
            self.ids[place] = found
        return found

    def _step(self, parent, name, make):
        if make:
            return self.den.make_folder(parent, name)
        row = self.den.db.execute("SELECT id FROM dirs WHERE parent = ? AND key = ? AND gone = ''",
                                  (parent, os.path.normcase(name))).fetchone()
        return row and row[0]

    def _old(self, source, rel):
        folder = self._folder(source, rel) if self.den else None
        return {} if folder is None else self.den.current(folder)

    def _blocks(self, src, count):
        with open(src, "rb") as f:
            while True:
                self.check_cancel()
                block = f.read(den_file.CHUNK)
                if not block:
                    return
                count[0] += len(block)
                self.done_bytes += len(block)
                self.tick(self.real(src))
                yield block

    def _store(self, top, source):
        den = self.den

        def copied():
            self.copied += 1

        for rel, files, present in self.walk(top):
            before = self._folder(source, rel)
            old = {} if before is None else den.current(before)
            if not rel and not present and old:
                self.problem(top, OSError("it is empty now; kept the existing backup"))
                continue
            folder = self._folder(source, rel, make=True)
            names = {os.path.normcase(n) for n in files}
            for key, item in old.items():
                # Gone, a folder that is a file now, or a file that is a folder now.
                if key not in present or item[1] and key in names or not item[1] and key not in names \
                        and os.path.isdir(os.path.join(top, rel, item[0])):
                    self.archived += den.remove(item)
            for name, info in files.items():
                self.check_cancel()
                item = old.get(os.path.normcase(name))
                if item and item[1]:
                    item = None
                if self.same(item, info):
                    self.unchanged += 1
                    continue
                src, count = os.path.join(top, rel, name), [0]
                try:
                    den.add(folder, name, info, self._blocks(src, count), item, copied)
                    self.archived += bool(item)
                except OSError as exc:
                    self.done_bytes -= count[0]
                    self.problem(src, exc)
            if time.monotonic() > self.save_at:
                den.save()
                self.save_at = time.monotonic() + self.SAVE_EVERY

    def _prune(self):
        if history_held(self.root):
            self.log("Older versions are not being cleaned up, because of the unusual changes.")
        elif self.keep_days > 0:
            count = self.den.prune((dt.datetime.now() - dt.timedelta(days=self.keep_days)).strftime(STAMP))
            if count:
                self.log(f"Removed {count:,} old versions (older than {self.keep_days} days)")
        self._progress(1, 1, "Saving")
        self.den.save(done=True)
        self.log(f"The backup file is now {human(os.path.getsize(den_path(self.dest)))}.")
        before = backup_root(self.dest)
        if os.path.isdir(os.path.join(before, "latest")):
            self.log(f"Note: {show(before)} is the older backup in a folder. It is not used any more. Delete it once you "
                     "have tested a restore.")


def backup_job(cfg, **hooks):
    return (FileBackup if cfg.get("single") else Backup)(**engine_args(cfg), **hooks)


class FileView:
    """A backup in one file, to look in and restore from. The same use as View, and exact for earlier backups."""

    def __init__(self, path, when="", password=None, use=""):
        self.path, key = den_path(path), key_of(den_path(path), password)
        # A list that is looked at often is kept. The others get a name of their own, so they never meet.
        self.cache = os.path.join(FILE_NOTES, (use or "read-" + os.urandom(6).hex()) + ".db")
        self.keep = bool(use)
        try:
            self.reader = den_file.Reader(self.path, key, self.cache, when)
        except OSError as exc:
            raise BackupError(f"Cannot open {show(self.path)}: {exc.strerror or exc}")
        self.logs = os.path.join(FILE_NOTES, "logs")
        self.open = self.reader.open
        if when and when not in self.reader.points(9999):
            self.close()
            raise BackupError("That backup is too old to go back to, or it did not finish.")

    def label(self, only):
        return show(self.path) + (f", {only}" if only else "")

    def times(self):
        return self.reader.points()

    def holds(self, path):
        return False

    def alive(self):
        return os.path.isfile(self.path)

    def find(self, parts):
        folder, rel = den_file.TOP, ""
        for depth, part in enumerate(parts, 1):
            below = self.reader.child(folder, os.path.normcase(part))
            if not below:
                file = self.reader.file(folder, os.path.normcase(part)) if depth == len(parts) else None
                return None, file and (file[0].name, file[0], file[1])
            folder, rel = below[0], os.path.join(rel, below[1])
        return [(folder, rel)], None

    def listing(self, folders, problem=None):
        (ident, rel), found = folders[0], {}
        below, files = self.reader.folder(ident)
        for name, entry, info in files:
            entry.name = os.path.join(rel, name)
            found[os.path.normcase(name)] = (name, None, entry, info)
        day = types.SimpleNamespace(st_size=0, st_mtime=0)
        for name, inside in below:
            found[os.path.normcase(name)] = (name, [(inside, os.path.join(rel, name))], None, day)
        return found

    def repair(self, entries):
        """Let the next backup copy these again."""
        lock, key = load_lock()
        with den_file.Writer(self.path, lock, key, os.path.join(FILE_NOTES, "write.db"), dt.datetime.now().strftime(STAMP)) as den:
            den.copy_again([e.ident for e in entries])
            den.save()

    def close(self):
        self.reader.close()
        if not self.keep:
            for name in (self.cache, self.cache + ".json"):
                with contextlib.suppress(OSError):
                    os.remove(name)


def open_view(place, when="", password=None, use=""):
    return FileView(place, when, password, use) if in_one_file(place) else View(backup_root(place or ""), when)


def safe_parts(path):
    """Split a path inside the backup, refusing anything that could lead out of it."""
    parts = [p for p in re.split(r"[\\/]+" if WINDOWS else "/+", path or "") if p not in ("", ".")]
    if any(p == ".." or "\0" in p or WINDOWS and ":" in p for p in parts) or os.path.isabs(path or ""):
        raise BackupError("That is not a folder in the backup.")
    return parts


class View:
    """The backup as it is now, or as it was right after an earlier backup.

    Each backup moves what it replaces into history/<its time>. So the state after an earlier backup is
    what later ones moved away, the oldest of those first, and otherwise what is in latest/. Files that
    were new after that time cannot be told apart, so they are included too.
    """

    def __init__(self, root, when=""):
        self.root, self.tops = root, [os.path.join(root, "latest")]
        if not os.path.isdir(self.tops[0]):
            raise BackupError(f"No backup found in {show(root)}.")
        if when:
            if when not in self.points(root):
                raise BackupError("That backup is too old to go back to, or it did not finish.")
            with contextlib.suppress(FileNotFoundError):
                later = sorted(n for n in os.listdir(os.path.join(root, "history")) if is_stamp(n) and n > when)
                self.tops = [os.path.join(root, "history", n) for n in later] + self.tops

        self.open, self.logs = open, os.path.join(root, "logs")

    def label(self, only):
        return show(os.path.join(self.root, "latest", only))

    def times(self):
        return self.points(self.root)

    def holds(self, path):
        return contains(show(self.root), show(path))

    def alive(self):
        return os.path.isdir(self.root)

    def repair(self, paths):
        """Let the next backup copy these again."""
        for path in paths:
            with contextlib.suppress(OSError):     # the date no longer fits, so it counts as changed
                os.utime(path, (86400, 86400))

    def close(self):
        pass

    @staticmethod
    def points(root, limit=60):
        """Times of finished backups that can still be put back, newest first."""
        found, oldest = [], load_json(os.path.join(root, MARKER)).get("pruned")
        if oldest is None:            # made by a version that did not note what it cleaned up, so be careful
            with contextlib.suppress(OSError):
                oldest = min(filter(is_stamp, os.listdir(os.path.join(root, "history"))), default=None)
        with contextlib.suppress(OSError):
            for name in sorted(os.listdir(os.path.join(root, "logs")), reverse=True):
                if oldest is None and found:
                    break
                stamp, kind = os.path.splitext(name)
                if len(found) >= limit or kind != ".log" or not is_stamp(stamp) \
                        or stamp < (oldest or ""):
                    continue
                with contextlib.suppress(OSError), open(os.path.join(root, "logs", name), "rb") as f:
                    f.seek(max(0, os.path.getsize(f.name) - 4000))
                    if b"\nDone. " in f.read():
                        found.append(stamp)
        return found

    def find(self, parts):
        """(folders that together make this folder, or None; the file as (name, path, stat), or None)"""
        folders = [t for t in self.tops if os.path.isdir(t)]
        for depth, part in enumerate(parts, 1):
            here = [os.path.join(f, part) for f in folders if os.path.lexists(os.path.join(f, part))]
            here = [p for p in here if contains(show(self.root), show(p)) and not is_link(p)]
            if not here:
                return None, None
            if not os.path.isdir(here[0]):
                return None, (os.path.basename(here[0]), here[0], os.lstat(here[0])) if depth == len(parts) else None
            folders = [p for p in here if os.path.isdir(p)]
        return folders, None

    @staticmethod
    def listing(folders, problem=lambda path, exc: None):
        """{key: (name, its folders or None, path, stat)}. Where two disagree, the first is right."""
        found = {}
        for folder in folders:
            try:
                with os.scandir(folder) as it:
                    for entry in it:
                        info, key = entry.stat(follow_symlinks=False), os.path.normcase(entry.name)
                        if stat.S_ISDIR(info.st_mode) and not linked(info):
                            if key not in found:
                                found[key] = (entry.name, [entry.path], entry.path, info)
                            elif found[key][1]:
                                found[key][1].append(entry.path)
                        elif stat.S_ISREG(info.st_mode) and key not in found:
                            found[key] = (entry.name, None, entry.path, info)
            except OSError as exc:
                problem(folder, exc)
        return found


def is_stamp(name):
    try:
        return bool(dt.datetime.strptime(name, STAMP))
    except ValueError:
        return False


def linked(info):
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) in (0xA000000C, 0xA0000003)


def is_link(path):
    try:
        return linked(os.lstat(path))
    except OSError:
        return True


class Restore(Job):
    doing = "restore"

    def __init__(self, dest, to, only="", overwrite=False, when="", flat=False, password=None, **kw):
        super().__init__(**kw)
        parts = safe_parts(only)
        self.only = os.path.join(*parts) if parts else ""
        self.to, self.overwrite, self.kept, self.flat = to, overwrite, 0, flat
        self.view = open_view(dest, when, password)
        self.opener = self.view.open
        self.folders, self.file = self.view.find(parts)
        if not self.folders and not self.file:
            self.view.close()
            raise BackupError(f"{only} is not in the backup.")
        if self.view.holds(to):
            raise BackupError("Restore to a folder outside the backup.")

    def target(self):
        """flat puts the chosen folder straight into `to`, without the folders above it."""
        path = os.path.dirname(self.only) if self.file else self.only
        if self.flat:
            path = "" if self.file else os.path.basename(path)
        return long_path(os.path.join(self.to, path))

    def tree(self):
        """Yield (relative folder, {name: (path, stat)})."""
        if self.file:
            yield "", {self.file[0]: self.file[1:]}
            return
        stack = [("", self.folders)]
        while stack:
            self.check_cancel()
            rel, folders = stack.pop()
            items = self.view.listing(folders, self.problem).values()
            yield rel, {name: (path, info) for name, below, path, info in items if not below}
            stack.extend((os.path.join(rel, name), below) for name, below, _, _ in items if below)

    def run(self):
        with single_run(), stay_awake(), contextlib.closing(self.view):
            self.log(f"Restoring {self.view.label(self.only)} to {self.to}")
            self.quiet = True
            for _, files in self.tree():
                self.total_bytes += sum(info.st_size for _, info in files.values())
            self.quiet = False
            target_top = self.target()
            os.makedirs(target_top, exist_ok=True)
            short = self.total_bytes + (SPARE_BYTES if self.flat else 0) - shutil.disk_usage(target_top).free
            if short > 0 and not self.overwrite:
                raise BackupError(f"Not enough space: {human(short)} more is needed.")
            for rel, files in self.tree():
                folder = os.path.join(target_top, rel) if rel else target_top
                try:
                    os.makedirs(folder, exist_ok=True)
                except OSError as exc:
                    self.problem(folder, exc)
                    continue
                for name, (path, info) in files.items():
                    self.check_cancel()
                    target = os.path.join(folder, name)
                    temp = os.path.join(folder, ".pcbackup-partial.tmp")
                    if os.path.lexists(target) and not self.overwrite:
                        self.kept += 1
                        continue
                    try:
                        self.copy(path, temp, info)
                        os.replace(temp, target)
                        self.copied += 1
                    except OSError as exc:
                        with contextlib.suppress(OSError):
                            os.remove(temp)
                        self.stop_if_fatal(exc, target_top)
                        self.problem(target, exc)
                    except Cancelled:
                        with contextlib.suppress(OSError):
                            os.remove(temp)
                        raise
            self._progress(1, 1, "Done")
            self.log(f"Done. {self.copied:,} restored, {self.kept:,} already there and left "
                     f"alone, {self.errors:,} skipped.")
            return 1 if self.errors else 0


class RestoreTest(Job):
    """Really restores a random set of files, checks them and deletes them again.

    A file that has not changed since is compared with the original on this PC. For the others the test shows
    that the backup can still be read. The next backup copies bad files again and keeps the old copy in history,
    as it does with any changed file. The names of bad files are only written to a log inside the backup.
    """
    doing = "test"
    FILES, EACH, ALL = 200, 200 * 1024 ** 2, 1024 ** 3

    def __init__(self, dest, sources, **kw):
        super().__init__(**kw)
        self.sources, self.compared, self.bad = sources, 0, []
        self.view = open_view(dest)
        self.opener = self.view.open

    def choose(self):
        """Every file has the same chance, however many there are."""
        chosen, seen = [], 0
        for source in self.sources:
            top, _ = self.view.find([p for p in mirror_name(source).split(os.sep) if p])
            if not top:
                continue                    # a drive that has never been connected
            stack = [("", top)]
            while stack:
                self.check_cancel()
                rel, folders = stack.pop()
                for name, below, path, info in self.view.listing(folders, self.problem).values():
                    if below:
                        stack.append((os.path.join(rel, name), below))
                    elif info.st_size <= self.EACH:
                        seen += 1
                        item = path, info, os.path.join(long_path(source), rel, name)
                        if len(chosen) < self.FILES:
                            chosen.append(item)
                        elif (spot := random.randrange(seen)) < self.FILES:
                            chosen[spot] = item
        random.shuffle(chosen)
        kept, size = [], 0
        for item in chosen:
            if size + item[1].st_size <= self.ALL:
                size += item[1].st_size
                kept.append(item)
        self.total_bytes = size
        return kept

    def digest(self, path):
        found = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(CHUNK), b""):
                self.check_cancel()
                found.update(block)
        return found.digest()

    def original(self, path, info):
        """The original's digest, or None if it has changed, is gone or is in use."""
        try:
            before = os.lstat(path)
            if linked(before) or getattr(before, "st_file_attributes", 0) & 0x00441000 \
                    or not self.same(("", False, info.st_size, info.st_mtime), before):
                return None
            found, after = self.digest(path), os.lstat(path)
            return found if (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns) else None
        except OSError:
            return None

    def run(self):
        folder = os.path.join(PRIVATE, "restore-test")
        with single_run(), stay_awake(), contextlib.closing(self.view):
            shutil.rmtree(folder, ignore_errors=True)
            os.makedirs(folder)
            os.makedirs(self.view.logs, exist_ok=True)
            log = os.path.join(self.view.logs, dt.datetime.now().strftime(STAMP) + "-restore-test.log")
            try:
                with open(log, "w", encoding="utf-8") as self.logfile:
                    self.log("Testing whether files can be restored...")
                    self._run(folder)
            finally:
                self.logfile = None
                shutil.rmtree(folder, ignore_errors=True)
        return 1 if self.errors else 0

    def _run(self, folder):
        files = self.choose()
        if not files and not self.errors:
            raise BackupError("There are no files in the backup to test.")
        if shutil.disk_usage(folder).free < max([i.st_size for _, i, _ in files], default=0) + SPARE_BYTES:
            raise BackupError("The test needs more free space on this PC.")
        temp = os.path.join(folder, "file.tmp")
        for path, info, source in files:
            self.check_cancel()
            try:
                self.copy(path, temp, info)
                got = self.digest(temp)
                if os.path.getsize(temp) != info.st_size:
                    raise OSError("the restored copy has the wrong size")
                want = self.original(source, info)
                if want and want != got and self.original(source, info) == want:
                    raise OSError("the restored copy is different from the file on this PC")
                self.compared += bool(want)
                self.copied += 1
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    raise BackupError("The test needs more free space on this PC.")
                if not self.view.alive():
                    raise BackupError("The destination disappeared. Was the drive unplugged?")
                self.problem(path, exc)
                self.bad.append(path)
            finally:
                with contextlib.suppress(OSError):
                    os.remove(temp)
        if self.bad:
            self.view.repair(self.bad)
        self.log(f"Restore test: {self.copied:,} files restored, {self.compared:,} of them identical to the "
                 f"originals on this PC, {self.errors:,} with a problem.")


# ---------------------------------------------------------------- daily schedule

def self_command(*args):
    if getattr(sys, "frozen", False):
        return [sys.executable, *args]
    exe = sys.executable
    if WINDOWS:                       # pythonw runs without a console window
        quiet = os.path.join(os.path.dirname(exe), "pythonw.exe")
        exe = quiet if os.path.isfile(quiet) else exe
    return [exe, os.path.abspath(__file__), *args]


SCHEDULE = os.path.join(HOME_DIR, "schedule.json")
TRAY_TASK = "back-it-UP tray"         # from before the app was renamed; kept so it is replaced, not doubled
OLD_APP = "back-it-UP"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def powershell(script, patience=180):
    """Runs Windows PowerShell and returns what it printed. Gives up after `patience` seconds."""
    script = ("$ErrorActionPreference = 'Stop'\n$ProgressPreference = 'SilentlyContinue'\ntry {\n" + script
              + "\n} catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }")
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    shell = os.path.join(system_folder(), "WindowsPowerShell", "v1.0", "powershell.exe")
    # Module paths from whatever started us (PowerShell 7, say) would make it load the wrong modules.
    clean = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
    try:
        done = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, errors="replace", env=clean, creationflags=0x08000000, timeout=patience)
    except subprocess.TimeoutExpired as exc:
        late = BackupError("Windows took too long to answer")
        late.output = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        raise late
    if done.returncode:
        lines = [x for x in done.stderr.splitlines() if x.strip()]
        raise BackupError("Windows refused: " + (lines[0].strip()[:200] if lines else "no reason given"))
    return done.stdout


def system_folder():
    """C:\\Windows\\System32, asked from Windows and not from the environment."""
    import ctypes
    buffer = ctypes.create_unicode_buffer(260)
    ctypes.windll.kernel32.GetSystemDirectoryW(buffer, 260)
    return buffer.value


def add_task(name, trigger, *args):
    def quote(text):
        return "'" + text.replace("'", "''") + "'"
    exe, *args = self_command(*args)
    argument = f" -Argument {quote(subprocess.list2cmdline(args))}" if args else ""
    powershell(
        f"$a = New-ScheduledTaskAction -Execute {quote(exe)}{argument}\n"
        f"$t = New-ScheduledTaskTrigger {trigger}\n"
        "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries "
        "-DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)\n"
        f"Register-ScheduledTask -TaskName {quote(name)} -Action $a -Trigger $t -Settings $s "
        + ("-RunLevel Highest " if is_admin() else "") + "-Force | Out-Null")


def remove_task(name):
    powershell(f"Get-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue | "
               "Unregister-ScheduledTask -Confirm:$false")


def start_with_windows(on):
    """Start in the tray at sign-in. As administrator if that is how the app is running now."""
    if INSTALLED or not WINDOWS:
        return
    import winreg
    if on and is_admin():             # first, so a refusal leaves the old arrangement in place
        add_task(TRAY_TASK, "-AtLogOn -User ([Security.Principal.WindowsIdentity]::GetCurrent().Name)",
                 "--tray")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        keep = on and not is_admin()
        if keep:
            winreg.SetValueEx(key, APP, 0, winreg.REG_SZ, subprocess.list2cmdline(self_command("--tray")))
        for name in (OLD_APP,) if keep else (APP, OLD_APP):
            with contextlib.suppress(OSError):
                winreg.DeleteValue(key, name)
    if not on and is_admin():
        remove_task(TRAY_TASK)


def follow_the_program():
    """After a rename, move or update, point the sign-in start and the daily backup at this copy.

    Returns a warning for the person, or "".
    """
    if INSTALLED or not (WINDOWS and getattr(sys, "frozen", False)):
        return ""
    import winreg
    here, at_sign_in = subprocess.list2cmdline(self_command("--tray")), False
    with contextlib.suppress(OSError), winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        for name in (APP, OLD_APP):
            with contextlib.suppress(OSError):
                at_sign_in = at_sign_in or (name, winreg.QueryValueEx(key, name)[0]) != (APP, here)
    stale = []
    if at_sign_in:
        try:
            start_with_windows(True)
        except (OSError, BackupError):
            stale.append("starting in the tray")
    plan = load_json(SCHEDULE)
    if plan.get("time", "off") != "off" and plan.get("exe") != self_command()[0]:
        try:
            schedule(plan["time"])
        except (OSError, BackupError):
            stale.append("the daily backup")
    if not stale:
        return ""
    return (f"WARNING: Windows still uses the old copy of this program for {' and '.join(stale)}. "
            "Open it as administrator once to fix that.")


def schedule(when):
    """Returns a message for the person. 'off' removes the schedule."""
    if when != "off":
        try:
            when = dt.datetime.strptime(when, "%H:%M").strftime("%H:%M")
        except ValueError:
            raise BackupError("Give the time as HH:MM, for example 20:00.")
        if not load_json(SETTINGS).get("dest"):
            raise BackupError("Run or save a backup first, so the schedule knows what to do.")
    if not WINDOWS and not INSTALLED:
        if when == "off":
            return "Run 'crontab -e' and delete the smartfox-den line."
        import shlex
        hour, minute = when.split(":")
        line = " ".join(shlex.quote(a) for a in self_command("run")).replace("%", "\\%")
        return ("Run 'crontab -e' and add this line:\n"
                f"{int(minute)} {int(hour)} * * * {line}")
    if INSTALLED:                     # the service watches the clock itself
        save_json(SCHEDULE, {"time": when, "fired": time.time()})
    else:
        if when == "off":
            remove_task(TASK_NAME)
        else:
            add_task(TASK_NAME, f"-Daily -At '{when}'", "run")
        save_json(SCHEDULE, {"time": when, "exe": self_command()[0]})
    if when == "off":
        return "Daily backup turned off."
    return (f"Daily backup set for {when}. If the PC is off then, it runs "
            + ("when it is next on." if INSTALLED else "the next time you are signed in."))


# ---------------------------------------------------------------- alerts

ALERTS = os.path.join(PRIVATE, "alerts.json")
ALERT_DEFAULTS = {"popup": True, "on_skipped": False, "on_ok": False, "webhook": "", "to": "",
                  "server": "", "port": 587, "from": "", "user": "", "password": ""}
SECRET = ("webhook", "password")      # anyone with the webhook link can post to the channel


def dpapi(data, protect):
    """Encrypt or decrypt with the Windows account, so a copied settings file is useless."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]

    source, result = Blob(len(data), ctypes.create_string_buffer(data, len(data))), Blob()
    crypt = ctypes.windll.crypt32
    call = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    flags = 1 | (4 if INSTALLED else 0)       # 4: this PC, not this person; the folder keeps others out
    if not call(ctypes.byref(source), None, None, None, None, flags, ctypes.byref(result)):
        raise OSError("Windows could not protect or read the saved password")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(result.data, ctypes.c_void_p))


def load_alerts():
    cfg = {**ALERT_DEFAULTS, **load_json(ALERTS)}
    for key in SECRET:
        if cfg[key] and WINDOWS:
            try:
                cfg[key] = dpapi(base64.b64decode(cfg[key]), False).decode()
            except (OSError, ValueError):
                cfg[key] = ""         # saved by another Windows account
    return cfg


def save_alerts(cfg):
    cfg = dict(cfg)
    if WINDOWS:
        for key in SECRET:
            if cfg[key]:
                cfg[key] = base64.b64encode(dpapi(cfg[key].encode(), True)).decode()
    save_json(ALERTS, cfg)
    if not WINDOWS:
        os.chmod(ALERTS, 0o600)


def check_alerts(cfg):
    """Raise BackupError if the settings cannot work."""
    from urllib.parse import urlsplit
    if cfg["webhook"]:
        link = urlsplit(cfg["webhook"])
        if not link.hostname or link.scheme != "https" and link.hostname not in ("localhost", "127.0.0.1"):
            raise BackupError("The chat link should start with https://")
    if cfg["to"]:
        if not cfg["server"]:
            raise BackupError("Email alerts need a mail server, for example smtp.gmail.com.")
        if not all("@" in a for a in cfg["to"].replace(";", ",").split(",") if a.strip()):
            raise BackupError("Check the address in 'Email to'.")
        if "@" not in (cfg["from"] or cfg["user"]):
            raise BackupError("Fill in 'From' with the address the alerts come from.")


def alert_text(status, reason="", job=None):
    """(title, lines). File names stay out of it, because alerts leave this PC."""
    title = {"ok": "Backup finished", "skipped": "Backup finished, some files skipped",
             "failed": "Backup FAILED", "test": "Test alert",
             "alarm": "WARNING: unusual changes to files", "untested": "Restore test FAILED"}[status]
    lines = ["Computer: " + platform.node(), "Time: " + dt.datetime.now().strftime("%Y-%m-%d %H:%M")]
    if reason:
        lines.append("Reason: " + reason)
    if job and job.alarm:
        lines += ["What: " + job.alarm, "To do: check the PC for ransomware. Older versions are being kept "
                  "until someone says this was expected"]
    if job:
        lines += [f"Copied: {job.copied:,} files ({human(job.done_bytes)})", f"Skipped: {job.errors:,} files"]
        if job.online_only:
            lines.append(f"Online-only, not backed up: {job.online_only:,} files")
        lines.append("Location: " + show(job.root))
    if status == "test":
        lines.append("Alerts are working.")
    return title, lines


def post_webhook(url, status, title, lines):
    import urllib.request
    from urllib.parse import urlsplit
    host = urlsplit(url).hostname or ""

    def is_at(*domains):
        return any(host == d or host.endswith("." + d) for d in domains)

    head = f"{APP}: {title}"
    if is_at("discord.com", "discordapp.com"):
        body = {"content": "\n".join([f"**{head}**", *lines]), "allowed_mentions": {"parse": []}}
    elif is_at("office.com", "logic.azure.com", "powerplatform.com", "powerautomate.com"):     # Teams
        colour = {"failed": "Attention", "alarm": "Attention", "untested": "Attention", "skipped": "Warning"}.get(status, "Good")
        facts = [dict(zip(("title", "value"), line.split(": ", 1))) for line in lines if ": " in line]
        body = {"type": "message", "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None,
            "content": {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                        "type": "AdaptiveCard", "version": "1.2", "body": [
                            {"type": "TextBlock", "text": head, "weight": "Bolder", "size": "Medium",
                             "color": colour, "wrap": True},
                            {"type": "FactSet", "facts": facts}]}}]}
    else:                             # Slack, and anything else that takes JSON with "text"
        text = "\n".join([head, *lines])
        if is_at("slack.com"):
            text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        body = {"text": text}
        if not is_at("slack.com"):
            body.update(status=status, computer=platform.node())
    request = urllib.request.Request(url, json.dumps(body).encode(), {
        "Content-Type": "application/json", "User-Agent": f"SmartFox-Den/{VERSION}"})
    with urllib.request.urlopen(request, timeout=20):
        pass


def send_email(cfg, title, lines):
    import smtplib
    import ssl
    from email.message import EmailMessage
    mail = EmailMessage()
    mail["Subject"] = f"[{APP}] {platform.node()}: {title}"
    mail["From"] = cfg["from"] or cfg["user"]
    mail["To"] = ", ".join(a.strip() for a in cfg["to"].replace(";", ",").split(",") if a.strip())
    mail.set_content("\n".join([title, "", *lines, "", f"{APP}, {COMPANY}"]))
    port, context = int(cfg["port"]), ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(cfg["server"], port, timeout=20, context=context)
    else:
        server = smtplib.SMTP(cfg["server"], port, timeout=20)
    with server:
        if port != 465:
            server.ehlo()
            if server.has_extn("starttls"):
                server.starttls(context=context)
                server.ehlo()
            elif cfg["user"]:
                raise OSError("the mail server offers no encryption, so the password was not sent")
        if cfg["user"]:
            server.login(cfg["user"], cfg["password"])
        server.send_message(mail)


def popup(title, text):
    """A Windows pop-up from a backup running without its window."""
    try:
        import pystray
        icon = pystray.Icon("back-it-up-alert", icon_image(32), APP)
        icon.run_detached()
        time.sleep(1)
        icon.notify(text, f"{APP}: {title}")
        time.sleep(8)                 # Windows drops the message if the icon goes too soon
        icon.stop()
    except Exception:
        pass


def wanted(cfg, status):
    return status in ("failed", "alarm", "untested", "test") or bool(cfg.get("on_" + status))


def send_alerts(status, reason="", job=None, cfg=None, unattended=False):
    """Tell everyone who asked. Returns a list of problems; a broken alert never breaks a backup."""
    cfg = cfg or load_alerts()
    if job and job.alarm and status != "failed":
        status = "alarm"
    if not wanted(cfg, status):
        return []
    title, lines = alert_text(status, reason, job)
    problems = []
    for name, use, send in (
            ("Chat", cfg["webhook"], lambda: post_webhook(cfg["webhook"], status, title, lines)),
            ("Email", cfg["to"], lambda: send_email(cfg, title, lines))):
        if use:
            try:
                send()
            except Exception as exc:
                detail = getattr(exc, "smtp_error", None) or getattr(exc, "reason", None) or exc
                if isinstance(detail, bytes):
                    detail = detail.decode("utf-8", "replace")
                problems.append(f"{name} alert was not sent: {detail or type(exc).__name__}")
    if status != "test":              # shown the next time the window opens
        with contextlib.suppress(OSError):
            save_json(LAST_RUN, {**load_json(LAST_RUN), "alert_problems": problems})
    if unattended and cfg["popup"] and WINDOWS and not INSTALLED:
        popup(title, reason or (f"{job.copied:,} files copied, {job.errors:,} skipped." if job else ""))
    return problems


# ---------------------------------------------------------------- dashboard

DASHBOARD = os.path.join(PRIVATE, "dashboard.json")
OUTBOX = os.path.join(PRIVATE, "outbox")
SEEN = os.path.join(PRIVATE, "seen.json")
UPDATE_NOTE = os.path.join(PRIVATE, "update.json")
TESTED = os.path.join(PRIVATE, "restore_test.json")      # how the last restore test went
RESTORED = os.path.join(PRIVATE, "restored.json")        # how the last restore for the dashboard went
DISKS = os.path.join(PRIVATE, "disks.json")              # drives that say they are failing


class Disconnected(Exception):
    """The dashboard no longer knows this computer."""


def load_link():
    link = load_json(DASHBOARD)
    if not link.get("token"):
        return None
    if WINDOWS:
        try:
            link["token"] = dpapi(base64.b64decode(link["token"]), False).decode()
        except (OSError, ValueError):
            return None               # connected by another Windows account
    return link


def call_dashboard(url, path, body, token=None):
    import urllib.error
    import urllib.request

    class Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_):
            return None               # never carry the token to another address

    headers = {"Content-Type": "application/json", "User-Agent": f"SmartFox-Den/{VERSION}"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url + path, json.dumps(body).encode(), headers)
    try:
        with urllib.request.build_opener(Stay).open(request, timeout=20) as answer:
            return json.loads(answer.read(1024 * 1024))
    except urllib.error.HTTPError as exc:
        try:
            message = json.loads(exc.read(10000))["error"]
        except (ValueError, KeyError, TypeError, OSError):
            message = f"The dashboard answered with error {exc.code}."
        if exc.code == 401 and token:
            raise Disconnected(message)
        raise BackupError(message)
    except (OSError, ValueError) as exc:
        raise BackupError(f"Cannot reach the dashboard: {getattr(exc, 'reason', None) or exc}")


def about_this_pc():
    return {"version": VERSION, "os": f"{platform.system()} {platform.release()}"[:80]}


def connect_dashboard(address, code):
    from urllib.parse import urlsplit
    address = address.strip()
    parts = urlsplit(address if "://" in address else "https://" + address)
    if not parts.hostname or parts.scheme != "https" and parts.hostname not in ("localhost", "127.0.0.1"):
        raise BackupError("The dashboard address should start with https://")
    url = f"{parts.scheme}://{parts.netloc}"
    answer = call_dashboard(url, "/api/enroll", {"code": code, "name": platform.node(), **about_this_pc()})
    token = answer["token"]
    if WINDOWS:
        token = base64.b64encode(dpapi(token.encode(), True)).decode()
    save_json(DASHBOARD, {"url": url, "token": token, "client": answer["client"]})
    if not WINDOWS:
        os.chmod(DASHBOARD, 0o600)
    return answer["client"]


def disconnect_dashboard():
    with contextlib.suppress(OSError):
        os.remove(DASHBOARD)
    shutil.rmtree(OUTBOX, ignore_errors=True)


def backup_info():
    """What the dashboard shows about this PC. Never file names."""
    cfg, free, size, hold, file = load_json(SETTINGS), None, None, {}, None
    if INSTALLED:                     # the service noted these while the backup drive was connected
        seen = load_json(SEEN)
        free, size, hold, file = seen.get("free"), seen.get("size"), seen.get("hold") or {}, seen.get("file")
    elif cfg.get("dest"):
        with contextlib.suppress(OSError, TypeError):
            size, _, free = shutil.disk_usage(cfg["dest"])
            hold = open_hold(notes_of(place_of(cfg)))

    def aged(path):                   # how long ago, because this PC's clock may be wrong
        note = load_json(path)
        return {**note, "age": max(0, round(time.time() - note.pop("when", 0)))} if note.get("id") else None

    return {"sources": cfg.get("sources", []), "dest": cfg.get("dest", ""), "free": free, "size": size,
            "single": bool(cfg.get("single")), "file": file if cfg.get("single") else None,
            "disks": load_json(DISKS).get("bad", []), "test": aged(TESTED), "restore": aged(RESTORED),
            "keep_days": cfg.get("keep_days", 30), "excludes": len(cfg.get("exclude", [])),
            "schedule": load_json(SCHEDULE).get("time", ""), "admin": is_admin(), "service": INSTALLED,
            "hold": {"since": round(hold["since"]), "why": hold.get("why", "")} if hold.get("since") else None,
            "update_error": load_json(UPDATE_NOTE).get("error", "")}


def queue_report(status, reason, job, seconds):
    """Saved to disk first, so a backup that ended while offline is still reported later."""
    if not load_link():
        return
    import uuid
    name = str(uuid.uuid4())
    report = {"id": name, "ended": time.time(), "status": status, "reason": reason, "seconds": round(seconds)}
    if job:
        report.update(copied=job.copied, bytes=job.done_bytes, skipped=job.errors, online_only=job.online_only,
                      alarm=job.alarm)
    with contextlib.suppress(OSError):
        save_json(os.path.join(OUTBOX, name + ".json"), report)


class Reporter:
    """Talks to the dashboard from its own thread: every minute, or every 10 seconds during a backup.

    can() lists the commands that make sense right now, and do(kind, args) carries one out and
    returns a short message. Anything else the server might send is ignored.
    """
    KINDS = ("run", "stop", "schedule", "keep_days", "update", "clear_alarm", "test", "browse", "restore")

    def __init__(self, current, can, do, on_status=lambda text: None):
        self.current, self.can, self.do, self.on_status = current, can, do, on_status
        self.results, self.wake, self.ended = [], threading.Event(), False
        self.eager = 0.0              # stay quick for a while after someone sends a command
        self.browsing = 0.0           # and quicker still while they look through a backup
        self.busy = threading.Lock()
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def loop(self):
        while not self.ended:
            pause = 60
            try:
                if load_link():
                    again = self.sync()
                    quick = self.current() or time.monotonic() < self.eager
                    pause = 1 if again else 2 if time.monotonic() < self.browsing else 10 if quick else 60
            except Disconnected:
                disconnect_dashboard()
                self.on_status("The dashboard removed this computer. It is no longer connected.")
            except Exception as exc:  # offline is normal; try again later
                self.on_status(str(exc))
            self.wake.wait(pause)
            self.wake.clear()

    def sync(self, last=False):
        """One exchange. Returns True if there are answers to send straight back."""
        with self.busy:
            link, job = load_link(), None if last else self.current()
            if not link:
                return False
            body = {**about_this_pc(), "info": backup_info(), "can": [] if last else self.can()}
            if job:
                body["info"]["doing"] = getattr(job, "doing", "backup")
                total = getattr(job, "total_bytes", 0)
                body.update(state="running", progress=int(100 * job.done_bytes / total) if total else 0)
            elif last or not engine_busy():
                body["state"] = "idle"
            sent = []
            with contextlib.suppress(OSError):
                for name in sorted(os.listdir(OUTBOX))[:50]:
                    report = load_json(os.path.join(OUTBOX, name))
                    if name.endswith(".json") and report:
                        report["age"] = max(0, round(time.time() - report.pop("ended", time.time())))
                        body.setdefault("jobs", []).append(report)
                        sent.append(name)
            answers, self.results = self.results, []
            body["results"] = answers
            try:
                reply = call_dashboard(link["url"], "/api/sync", body, link["token"])
            except BaseException:
                self.results = answers + self.results
                raise
            for name in sent:
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(OUTBOX, name))
            self.on_status("")
            for command in reply.get("commands", []):
                kind = command.get("kind")
                if kind not in self.KINDS:
                    continue
                self.eager = time.monotonic() + 180
                if kind == "browse":
                    self.browsing = time.monotonic() + 90
                try:
                    message, ok = self.do(kind, command.get("args") or {}), True
                except Exception as exc:
                    message, ok = str(exc), False
                answer = {"id": command.get("id"), "ok": ok, "message": message}
                if isinstance(message, dict):
                    answer.update(message="", data=message)
                self.results.append(answer)
            return bool(self.results)

    def finish(self):
        """The last word of a backup that runs without a window."""
        self.ended = True
        self.wake.set()
        with contextlib.suppress(Exception):
            self.sync(last=True)


def remote_schedule(args):
    when = args.get("time")
    if when != "off" and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(when)):
        raise BackupError("That is not a time.")
    if not WINDOWS and not INSTALLED:
        raise BackupError("The daily time can only be changed from here on Windows.")
    return schedule(when)


def remote_keep_days(args):
    """The limit is checked here too, so a hijacked dashboard cannot wipe the old versions."""
    days = args.get("days")
    if type(days) is not int or days != 0 and not 7 <= days <= 3650:
        raise BackupError("Old versions are kept for at least 7 days.")
    save_json(SETTINGS, {**load_json(SETTINGS), "keep_days": days})
    return "Kept for ever" if days == 0 else f"Kept for {days} days"


def look_inside(dest, args):
    """One folder of the backup, for someone choosing what to restore. This is the only time names are sent."""
    path, when = args.get("path") or "", args.get("when") or ""
    if not isinstance(path, str) or not isinstance(when, str) or len(path) > 1000:
        raise BackupError("That is not a folder in the backup.")
    parts, problems, items, room, more = safe_parts(path), [], [], 40_000, False
    with contextlib.closing(open_view(dest, when, use="look")) as view:
        folders, _ = view.find(parts)
        if not folders:
            raise BackupError("That folder is not in the backup.")
        found = view.listing(folders, lambda path, exc: problems.append(exc))
        points = view.times()
    if problems and not found:
        raise BackupError("The backup could not be read.")
    for name, below, _, info in sorted(found.values(), key=lambda i: (not i[1], i[0].lower())):
        item = [name, None if below else info.st_size, round(info.st_mtime)]
        room -= len(json.dumps(item)) + 2
        if room < 0 or len(items) >= 500:
            more = True
            break
        items.append(item)
    return {"path": "/".join(parts), "when": when, "items": items, "more": more, "points": points}


def owner_of(path):
    """The SID of the person whose profile holds this path in the backup, or None."""
    if not WINDOWS:
        return None
    import winreg
    wanted = os.path.normcase(os.path.join(*safe_parts(path)) if path else "") + os.sep
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList") as top:
        for i in range(winreg.QueryInfoKey(top)[0]):
            sid = winreg.EnumKey(top, i)
            if not re.fullmatch(r"S-1-(5-21|12-1)(-\d+)+", sid):
                continue
            with contextlib.suppress(OSError), winreg.OpenKey(top, sid) as key:
                home = os.path.expandvars(winreg.QueryValueEx(key, "ProfileImagePath")[0])
                if wanted.startswith(os.path.normcase(mirror_name(home)) + os.sep):
                    return sid
    return None


def new_restore_folder():
    """A new folder that only administrators can open. Made in private and then moved into place, so that
    nobody can prepare it or slip something into it."""
    name = "Restored files " + dt.datetime.now().strftime("%Y-%m-%d %H%M%S")
    place = os.path.join(os.path.splitdrive(system_folder())[0] + "\\" if WINDOWS else os.path.expanduser("~"), name)
    temp = os.path.join(PRIVATE, "restore-" + os.urandom(8).hex())
    os.makedirs(temp, 0o700)
    try:
        if WINDOWS:
            code, said = tool("icacls.exe", temp, "/inheritance:r", "/grant:r", f"{SYSTEM}:(OI)(CI)F",
                              f"{ADMINS}:(OI)(CI)F", "/Q")
            if code:
                raise OSError(said.strip() or "icacls failed")
        os.rename(temp, place)
    except OSError as exc:
        os.rmdir(temp)
        raise BackupError(f"Cannot make a folder for the restored files: {exc}")
    return place


DISK_SCRIPT = r"""
$bad = @{}; $all = @(Get-PhysicalDisk)
foreach ($d in $all) { $h = "$($d.HealthStatus)"
  if ($h -in 'Warning', 'Unhealthy', '1', '2') { $bad["$($d.FriendlyName)"] = 'Windows reports a problem with it' } }
try {
  $says = @(Get-CimInstance -Namespace root/wmi -ClassName MSStorageDriver_FailurePredictStatus | Where-Object PredictFailure)
  foreach ($s in $says) { $id = $s.InstanceName -replace '_\d+$', ''
    $d = Get-CimInstance Win32_DiskDrive | Where-Object { $_.PNPDeviceID -eq $id } | Select-Object -First 1
    $name = 'A drive'; if ($d) { $name = "$($d.Model)" }
    $bad[$name] = 'it predicts that it will fail soon' }
} catch { }
@{ checked = $all.Count; bad = @($bad.Keys | ForEach-Object { @{ name = $_; why = $bad[$_] } }) } | ConvertTo-Json -Depth 4 -Compress
"""


def check_disks():
    """Ask Windows which drives are failing. USB and network drives often do not say."""
    found = json.loads(powershell(DISK_SCRIPT, 90))
    bad = [{"name": str(d["name"]).strip()[:80], "why": str(d["why"])[:80]} for d in found.get("bad") or []][:8]
    save_json(DISKS, {"when": time.time(), "checked": found.get("checked"), "bad": bad})
    return bad


# ---------------------------------------------------------------- network shares

SHARE = os.path.join(PRIVATE, "share.json")


def share_of(path):
    """\\\\server\\share from a network path, or None."""
    found = re.match(r"^\\\\[^\\/?.][^\\/]*\\[^\\/]+", path or "")
    return found and found.group()


def save_share(user, password):
    save_json(SHARE, {"user": user, "password": base64.b64encode(
        dpapi(password.encode(), True) if WINDOWS else password.encode()).decode() if password else ""})


def load_share():
    saved = load_json(SHARE)
    try:
        password = base64.b64decode(saved.get("password", ""))
        password = (dpapi(password, False) if WINDOWS and password else password).decode()
    except (OSError, ValueError):
        password = ""
    return saved.get("user", ""), password


SHARE_LOCK, SHARE_USERS = threading.Lock(), {}


@contextlib.contextmanager
def connected(dest, sign_in=None):
    """Sign in to the network share for as long as it is needed. The service has no share of its own."""
    share = WINDOWS and share_of(dest)
    user, password = sign_in or load_share()
    if not share or not user:
        yield
        return
    import ctypes
    from ctypes import wintypes

    class Resource(ctypes.Structure):
        _fields_ = [("scope", wintypes.DWORD), ("type", wintypes.DWORD), ("display", wintypes.DWORD),
                    ("usage", wintypes.DWORD), ("local", wintypes.LPWSTR), ("remote", wintypes.LPWSTR),
                    ("comment", wintypes.LPWSTR), ("provider", wintypes.LPWSTR)]

    network = ctypes.windll.mpr
    target = Resource(type=1, remote=share)
    key = share.lower()
    with SHARE_LOCK:                  # someone may look through the backup while another one runs
        if not SHARE_USERS.get(key):
            code = network.WNetAddConnection2W(ctypes.byref(target), password, user, 0)
            if code == 1219:          # already connected as someone else
                network.WNetCancelConnection2W(share, 0, True)
                code = network.WNetAddConnection2W(ctypes.byref(target), password, user, 0)
            if code:
                raise BackupError(f"Cannot sign in to {share}: {ctypes.FormatError(code).strip()}")
        SHARE_USERS[key] = SHARE_USERS.get(key, 0) + 1
    try:
        yield
    finally:
        with SHARE_LOCK:
            SHARE_USERS[key] -= 1
            if not SHARE_USERS[key]:
                network.WNetCancelConnection2W(share, 0, True)


def mapped_drive(drive, anyone=False):
    """Where a person's network drive leads, such as \\\\nas\\share, or None. A window that runs as administrator
    cannot use that person's drives, but it can look up where they go. anyone: of whoever is signed in."""
    import winreg
    places = [(winreg.HKEY_CURRENT_USER, "")]
    if anyone:
        people = (winreg.EnumKey(winreg.HKEY_USERS, i) for i in range(winreg.QueryInfoKey(winreg.HKEY_USERS)[0]))
        places += [(winreg.HKEY_USERS, sid + "\\") for sid in people if re.fullmatch(r"S-1-(5-21|12-1)(-\d+)+", sid)]
    for hive, start in places:
        with contextlib.suppress(OSError), winreg.OpenKey(hive, f"{start}Network\\{drive[0]}") as key:
            return winreg.QueryValueEx(key, "RemotePath")[0].rstrip("\\")
    return None


def why_not_found(dest):
    """The service's own words for a destination that is not there."""
    drive = os.path.splitdrive(dest or "")[0]
    with contextlib.suppress(OSError):
        if WINDOWS and re.fullmatch(r"[A-Za-z]:", drive) and not os.path.exists(drive + "\\") and mapped_drive(drive, True):
            return (f"{drive} is a network drive that only belongs to a person's own Windows sign-in, so the backup service "
                    "cannot see it. On this PC, open SmartFox Den, press Change settings, and enter the sign-in for the NAS.")
    return None


def without_drive_letter(path):
    """Z:\\Backups -> \\\\nas\\share\\Backups. The service cannot see a person's mapped drives."""
    drive, rest = os.path.splitdrive(path)
    if not WINDOWS or not re.fullmatch(r"[A-Za-z]:", drive):
        return path
    import ctypes
    buffer, size = ctypes.create_unicode_buffer(1024), ctypes.c_ulong(1024)
    where = buffer.value if not ctypes.windll.mpr.WNetGetConnectionW(drive, buffer, ctypes.byref(size)) else None
    if not where and not os.path.exists(drive + "\\"):
        where = mapped_drive(drive)
    return where.rstrip("\\") + rest if share_of(where) else path


# ---------------------------------------------------------------- the Windows service

SERVICE = "SmartFoxDen"


def ask_service(request):
    """Any person may ask for these two, and nothing else can be said this way."""
    if request in ("run", "stop"):
        with contextlib.suppress(FileExistsError):
            os.close(os.open(os.path.join(INBOX, request), os.O_CREAT | os.O_EXCL | os.O_WRONLY))


class Service:
    """Does the backups for the whole PC, whether or not anyone is signed in."""

    def __init__(self):
        self.ending = threading.Event()
        self.lock = threading.Lock()
        self.thread = self.job = None
        self.cancel = threading.Event()
        self.lines, self.progress, self.run_number, self.note = [], (0, 0, ""), 0, None
        self.link_status, self.written, self.updating = "", None, False
        self.next_check = time.monotonic() + 60

    # -- doing backups

    def busy(self):
        return bool(self.thread and self.thread.is_alive())

    def start(self, work=None, *args):
        with self.lock:
            if self.busy():
                raise BackupError("This PC is busy with a backup, test or restore. Try again when it is done.")
            if self.updating:
                raise BackupError("An update is being installed.")
            if not load_json(SETTINGS).get("dest"):
                raise BackupError("No backup is set up on this PC yet.")
            self.cancel.clear()
            self.lines, self.progress = [], (0, 0, "Starting")
            self.run_number += 1
            self.thread = threading.Thread(target=work or self.backup, args=args, daemon=True)
            self.thread.start()

    def say(self, text):
        if not text.startswith(("SKIPPED", "Restoring ")):      # everyone can read the status, so no file names
            self.lines = (self.lines + [text])[-100:]

    def backup(self):
        started, status, reason, cfg = time.monotonic(), "failed", "", load_json(SETTINGS)
        self.job = job = None
        self.reporter.wake.set()
        try:
            with connected(cfg.get("dest")):
                try:
                    job = self.job = backup_job(cfg, cancel=self.cancel, log=self.say, progress=self.tick)
                    status = "skipped" if job.run() else "ok"
                finally:
                    self.look(cfg)
        except Cancelled:
            status = "cancelled"
            self.say("Stopped. The next backup picks up where this one left off.")
        except Exception as exc:
            reason = str(exc) if isinstance(exc, BackupError) else f"Something went wrong: {exc}"
            reason = job is None and why_not_found(cfg.get("dest")) or reason
            self.say("FAILED: " + reason)
        if status == "failed" and (job is None or not load_json(LAST_RUN).get("result")):
            with contextlib.suppress(OSError):
                save_json(LAST_RUN, {"when": dt.datetime.now().isoformat(" ", "minutes"), "result": "failed"})
        self.job = None
        if status != "cancelled":
            queue_report(status, reason, job, time.monotonic() - started)
            cfg = load_alerts()
            for problem in send_alerts(status, reason, job, cfg=cfg):
                self.say("WARNING: " + problem)
            shown = "alarm" if job and job.alarm and status != "failed" else status
            if cfg["popup"] and wanted(cfg, shown):
                title, _ = alert_text(shown)
                text = reason or (job.alarm if job else "") or f"{job.copied:,} files copied, {job.errors:,} skipped."
                self.note = {"id": str(time.time()), "title": title, "text": text[:250]}
        self.reporter.wake.set()
        if status in ("ok", "skipped") and not job.alarm and self.test_due() and not self.ending.is_set():
            self.test()

    @staticmethod
    def test_due():
        """Every week, after a good backup. After a failed test, again the next day."""
        last = load_json(TESTED)
        return not 0 <= time.time() - last.get("when", 0) < (6.5 * 86400 if last.get("ok") else 20 * 3600)

    def test(self):
        import uuid
        cfg, job, reason = load_json(SETTINGS), None, ""
        self.reporter.wake.set()
        try:
            with connected(cfg.get("dest")):
                if not (os.path.isfile(den_path(cfg["dest"])) if cfg.get("single") else
                        os.path.isdir(os.path.join(backup_root(cfg.get("dest") or ""), "latest"))):
                    raise BackupError(f"Cannot find the backup in {cfg.get('dest')}. Is the drive connected?")
                job = self.job = RestoreTest(place_of(cfg), cfg.get("sources") or default_sources(cfg["dest"]),
                                             cancel=self.cancel, log=self.say, progress=self.tick)
                if job.run():
                    reason = (f"{job.errors:,} of the files or folders tried could not be restored correctly. "
                              "The next backup copies them again. Their names are in the newest restore-test log "
                              + (f"in {FILE_NOTES}" if cfg.get("single") else "inside the backup"))
        except Cancelled:
            self.say("The restore test was stopped.")
            return
        except Exception as exc:
            reason = str(exc) if isinstance(exc, BackupError) else f"Something went wrong: {exc}"
        finally:
            self.job = None
            self.reporter.wake.set()
        with contextlib.suppress(OSError):
            save_json(TESTED, {"id": str(uuid.uuid4()), "when": time.time(), "ok": not reason, "reason": reason[:300],
                               "files": job.copied if job else 0, "compared": job.compared if job else 0})
        self.reporter.wake.set()
        if reason:
            self.say("RESTORE TEST FAILED: " + reason)
            cfg = load_alerts()
            for problem in send_alerts("untested", reason, cfg=cfg):
                self.say("WARNING: " + problem)
            if cfg["popup"]:
                self.note = {"id": str(time.time()), "title": alert_text("untested")[0], "text": reason[:250]}

    def restore(self, path, when):
        """For the dashboard. Always into a new folder, so nothing on the PC is overwritten."""
        import uuid
        cfg, job, reason, to, status = load_json(SETTINGS), None, "", "", "failed"
        self.say("Files are being restored, as asked on the dashboard.")
        self.reporter.wake.set()
        try:
            with connected(cfg.get("dest")):
                to = new_restore_folder()
                job = self.job = Restore(place_of(cfg), to, path, when=when, flat=True, cancel=self.cancel,
                                         log=self.say, progress=self.tick)
                status = "skipped" if job.run() else "ok"
        except Cancelled:
            status = "cancelled"
            self.say("The restore was stopped. What was already restored is still there.")
        except Exception as exc:
            reason = str(exc) if isinstance(exc, BackupError) else f"Something went wrong: {exc}"
        self.job = None
        if to and not (job and job.copied):
            with contextlib.suppress(OSError):
                shutil.rmtree(to)
                to = ""
        if to and WINDOWS:            # only now, so nobody can meddle while files are still being written
            with contextlib.suppress(OSError):
                person = owner_of(path)
                if person:
                    tool("icacls.exe", to, "/grant", f"*{person}:(OI)(CI)RX", "/Q")
        if reason:
            self.say("The restore failed.")          # the reason may name a folder, and everyone can read this
        with contextlib.suppress(OSError):
            save_json(RESTORED, {"id": str(uuid.uuid4()), "when": time.time(), "status": status, "reason": reason[:300],
                                 "to": to, "files": job.copied if job else 0, "skipped": job.errors if job else 0})
        self.reporter.wake.set()

    def tick(self, done, total, text):
        doing = {"test": "Testing a restore", "restore": "Restoring files"}.get(getattr(self.job, "doing", ""))
        self.progress = done, total, doing or (text if not total else "Copying files")

    def look(self, cfg):
        """Remember what can only be seen while the backup drive is connected."""
        with contextlib.suppress(OSError, BackupError):
            size, _, free = shutil.disk_usage(cfg["dest"])
            save_json(SEEN, {"free": free, "size": size, "hold": open_hold(notes_of(place_of(cfg))),
                             "file": os.path.getsize(den_path(cfg["dest"])) if cfg.get("single") else None})

    def check_drives(self):
        """Once a day, and an hour later if Windows did not answer."""
        with contextlib.suppress(Exception):
            check_disks()
            self.next_check = time.monotonic() + 86400
            self.reporter.wake.set()

    # -- requests

    def can(self):
        if self.updating:
            return []
        always = ["schedule", "keep_days", "clear_alarm", "browse"]
        return always + (["stop"] if self.busy() else [] if engine_busy() else ["run", "update", "test", "restore"])

    def do(self, kind, args):
        if kind == "run":
            self.start()
            return "Started"
        if kind == "stop":
            self.cancel.set()
            return "Stopping"
        if kind == "schedule":
            return remote_schedule(args)
        if kind == "keep_days":
            return remote_keep_days(args)
        if kind == "test":
            self.start(self.test)
            return "Started"
        if kind == "browse":
            cfg = load_json(SETTINGS)
            with connected(cfg.get("dest")):
                return look_inside(place_of(cfg), args)
        if kind == "restore":
            path, when = args.get("path"), args.get("when") or ""
            if not isinstance(path, str) or not isinstance(when, str) or len(path) > 1000 or not safe_parts(path):
                raise BackupError("Choose a folder or file to restore.")
            self.start(self.restore, path, when)
            return "Started"
        if kind == "clear_alarm":
            cfg = load_json(SETTINGS)
            with connected(cfg.get("dest")):
                clear_hold(notes_of(place_of(cfg)))
                self.look(cfg)
            return f"Cleared. Clean-up starts again in {CALM_DAYS} days"
        if kind == "update":
            version = args.get("version")
            try:
                if den_update.number(version) <= den_update.number(VERSION):
                    return f"Already on version {VERSION}"
            except den_update.UpdateError as exc:
                raise BackupError(str(exc))
            with self.lock:
                if self.busy() or self.updating:
                    raise BackupError("Busy. Try again in a few minutes.")
                self.updating = True
            threading.Thread(target=self.update, args=(version,), daemon=True).start()
            return f"Installing version {version}"
        raise BackupError("Unknown request.")

    def update(self, version):
        """Download, check the signature, then hand over to the setup program, which restarts this service."""
        import urllib.request
        folder = os.path.join(PRIVATE, "update")
        try:
            base = den_update.RELEASES.format(version=version)
            shutil.rmtree(folder, ignore_errors=True)
            os.makedirs(folder)
            with urllib.request.urlopen(base + "update.json", timeout=30) as answer:
                info = den_update.check(answer.read(10000).decode("utf-8"), version, VERSION)
            target, digest, size = os.path.join(folder, info["file"]), hashlib.sha256(), 0
            with urllib.request.urlopen(base + info["file"], timeout=60) as answer, open(target, "wb") as out:
                while True:
                    block = answer.read(256 * 1024)
                    size += len(block)
                    if not block or size > info["size"]:
                        break
                    digest.update(block)
                    out.write(block)
            if size != info["size"] or digest.hexdigest() != info["sha256"]:
                raise BackupError("The download was damaged, so it was not installed.")
            save_json(UPDATE_NOTE, {"to": version, "from": VERSION})
            self.reporter.wake.set()
            self.ending.wait(8)       # let the dashboard hear that it has begun
            subprocess.Popen([target, "/S"], cwd=folder, creationflags=0x00000008 | 0x00000200, close_fds=True)
            self.ending.wait(600)     # setup stops this service; if it has not by then, it failed
            raise BackupError("The setup program did not finish.")
        except Exception as exc:
            if not self.ending.is_set():
                save_json(UPDATE_NOTE, {"error": f"Update to {version} failed: {exc}"[:300]})
        finally:
            self.updating = False
            self.reporter.wake.set()

    def after_update(self):
        note = load_json(UPDATE_NOTE)
        if note.get("to"):
            save_json(UPDATE_NOTE, {} if note["to"] == VERSION else {
                "error": f"Update to {note['to']} did not start properly, so version {VERSION} was kept."})
        shutil.rmtree(os.path.join(PRIVATE, "update"), ignore_errors=True)

    # -- the clock and the status everyone can see

    @staticmethod
    def due(plan, now=None):
        """True once per day at the chosen time, also when the PC was off at that moment."""
        if not re.fullmatch(r"\d\d:\d\d", str(plan.get("time", ""))):
            return False
        now = now or dt.datetime.now()
        hour, minute = map(int, plan["time"].split(":"))
        last = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if last > now:
            last -= dt.timedelta(days=1)
        return plan.get("fired", 0) < last.timestamp()

    def step(self):
        with contextlib.suppress(OSError):
            for name in os.listdir(INBOX):
                path = os.path.join(INBOX, name)
                with contextlib.suppress(OSError):
                    os.remove(path) if not os.path.isdir(path) or os.path.islink(path) else os.rmdir(path)
                if name in ("run", "stop"):
                    with contextlib.suppress(BackupError):
                        self.do(name, {})
        plan = load_json(SCHEDULE)
        if self.due(plan) and not self.busy() and not self.updating:
            save_json(SCHEDULE, {**plan, "fired": time.time()})
            with contextlib.suppress(BackupError):
                self.start()
        if WINDOWS and time.monotonic() > self.next_check:
            self.next_check = time.monotonic() + 3600
            threading.Thread(target=self.check_drives, daemon=True).start()
        self.show()

    def show(self):
        done, total, text = self.progress
        link = load_link() or {}
        status = {"version": VERSION, "exe": self_command()[0], "state": "running" if self.busy() else "idle",
                  "done": done, "total": total, "text": text, "lines": self.lines, "run": self.run_number,
                  "note": self.note, "client": link.get("client", ""), "url": link.get("url", ""),
                  "link_status": self.link_status, "hold": (load_json(SEEN).get("hold") or {}).get("why", "")}
        now = time.monotonic()
        if not self.written or status != self.written[0] or now - self.written[1] > 10:
            with contextlib.suppress(OSError):
                save_json(STATUS, {**status, "beat": time.time()})
                self.written = status, now

    def run(self):
        os.makedirs(INBOX, exist_ok=True)
        self.after_update()
        shutil.rmtree(os.path.join(PRIVATE, "restore-test"), ignore_errors=True)     # after a power cut
        with contextlib.suppress(OSError):
            for name in os.listdir(FILE_NOTES):
                if name.startswith("read-"):
                    os.remove(os.path.join(FILE_NOTES, name))
        if WINDOWS:
            with contextlib.suppress(Exception):
                Snapshots.forget_old()
            remove_old_versions()
        self.reporter = Reporter(lambda: self.job, self.can, self.do, lambda text: setattr(self, "link_status", text))
        while not self.ending.wait(1):
            try:
                self.step()
            except Exception as exc:  # one bad moment must not end the service
                self.say(f"WARNING: {exc}")
        self.cancel.set()
        if self.thread:
            self.thread.join(20)


def remove_old_versions():
    """Earlier versions stay until nothing uses them, such as a tray icon that is still running."""
    here = os.path.dirname(sys.executable)
    if not (INSTALLED and getattr(sys, "frozen", False)):
        return
    parent = os.path.dirname(here)
    for name in os.listdir(parent):
        path = os.path.join(parent, name)
        if re.fullmatch(r"\d+\.\d+\.\d+(\.old)?", name) and os.path.normcase(path) != os.path.normcase(here):
            with contextlib.suppress(OSError):     # renaming fails while a program in it is running
                old = path if name.endswith(".old") else path + ".old"
                os.rename(path, old)
                shutil.rmtree(old, ignore_errors=True)


def serve():
    """Entry point when Windows starts the service."""
    import ctypes
    from ctypes import wintypes
    api = ctypes.windll.advapi32

    class State(ctypes.Structure):
        _fields_ = [(n, wintypes.DWORD) for n in ("type", "state", "accepts", "exit", "specific", "check", "wait")]

    main_type = ctypes.WINFUNCTYPE(None, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR))
    control_type = ctypes.WINFUNCTYPE(wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p)

    class Entry(ctypes.Structure):
        _fields_ = [("name", wintypes.LPWSTR), ("main", main_type)]

    api.RegisterServiceCtrlHandlerExW.restype = wintypes.HANDLE
    api.RegisterServiceCtrlHandlerExW.argtypes = [wintypes.LPCWSTR, control_type, ctypes.c_void_p]
    api.SetServiceStatus.argtypes = [wintypes.HANDLE, ctypes.POINTER(State)]
    service, handle = Service(), [None]

    def tell(state, wait=0, code=0):
        api.SetServiceStatus(handle[0], ctypes.byref(State(0x10, state, 0x105 if state == 4 else 0, code, 0, 0, wait)))

    def control(code, *_):
        if code in (1, 5, 0x0F):      # stop, shutdown, preshutdown
            tell(3, 30000)
            service.ending.set()
            service.cancel.set()
        return 0

    def main(*_):
        handle[0] = api.RegisterServiceCtrlHandlerExW(SERVICE, on_control, None)
        tell(4)
        code = 0
        try:
            service.run()
        except Exception:
            import traceback
            code = 1
            with contextlib.suppress(OSError), open(os.path.join(PRIVATE, "service-error.log"), "w") as f:
                traceback.print_exc(file=f)
        tell(1, code=code)

    on_control, on_main = control_type(control), main_type(main)
    table = (Entry * 2)(Entry(SERVICE, on_main), Entry(None, main_type()))
    return 0 if api.StartServiceCtrlDispatcherW(table) else 1


# ---------------------------------------------------------------- installing

SYSTEM, ADMINS, USERS = "*S-1-5-18", "*S-1-5-32-544", "*S-1-5-32-545"


def tool(name, *args):
    done = subprocess.run([os.path.join(system_folder(), name), *args], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                          creationflags=0x08000000)
    return done.returncode, done.stdout


def must(name, *args):
    code, output = tool(name, *args)
    if code:
        raise BackupError(f"{name} {args[0]} failed ({code}): {output.strip()[:300]}")


def service_state():
    """1 stopped, 4 running, others in between, 0 not installed."""
    code, output = tool("sc.exe", "query", SERVICE)
    found = re.search(r"STATE\s*:\s*(\d)", output) or re.search(r":\s+(\d)\s+[A-Z_]{6,}\s*$", output, re.M)
    return int(found[1]) if not code and found else 0


def stop_service():
    if service_state() in (0, 1):
        return
    tool("sc.exe", "stop", SERVICE)
    for _ in range(60):
        if service_state() == 1:
            return
        time.sleep(0.5)
    raise BackupError("The old service did not stop.")


def service_program():
    import winreg
    with contextlib.suppress(OSError), winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, rf"SYSTEM\CurrentControlSet\Services\{SERVICE}") as key:
        return winreg.QueryValueEx(key, "ImagePath")[0]
    return ""


def private_folders():
    """Program data folders can be made by anyone, so an existing one is only used if we own it."""
    if os.path.lexists(DATA):
        owner = powershell("$o = (Get-Acl -LiteralPath '" + DATA.replace("'", "''") + "').GetOwner("
                           "[Security.Principal.SecurityIdentifier]).Value\n"
                           "if ((Get-Item -LiteralPath '" + DATA.replace("'", "''") + "' -Force).LinkType) { 'link' } else { $o }").strip()
        if owner not in ("S-1-5-18", "S-1-5-32-544"):
            os.rename(DATA, f"{DATA}.not-ours-{int(time.time())}")
    for folder in (DATA, PRIVATE, INBOX):
        os.makedirs(folder, exist_ok=True)
    full = [f"{SYSTEM}:(OI)(CI)F", f"{ADMINS}:(OI)(CI)F"]
    must("icacls.exe", DATA, "/setowner", ADMINS, "/T", "/C", "/Q")
    must("icacls.exe", DATA, "/inheritance:r", "/grant:r", *full, f"{USERS}:(OI)(CI)RX", "/Q")
    must("icacls.exe", PRIVATE, "/inheritance:r", "/grant:r", *full, "/Q")
    must("icacls.exe", INBOX, "/inheritance:r", "/grant:r", *full, f"{USERS}:(RX,WD)", "/Q")


def bring_settings():
    """Move the settings of a copy that was run by hand into the installed one."""
    def old(name):
        return os.path.join(USER_DIR, name)

    if os.path.exists(SETTINGS) or not load_json(old("settings.json")).get("dest"):
        return
    save_json(SETTINGS, load_json(old("settings.json")))
    for name, keys in (("alerts.json", SECRET), ("dashboard.json", ("token",))):
        found = load_json(old(name))
        for key in keys:
            if found.get(key) and WINDOWS:
                try:
                    found[key] = base64.b64encode(dpapi(dpapi(base64.b64decode(found[key]), False), True)).decode()
                except (OSError, ValueError):
                    found[key] = ""
        if found:
            save_json(os.path.join(PRIVATE, name), found)
    when = load_json(old("schedule.json")).get("time")
    if when:
        save_json(SCHEDULE, {"time": when, "fired": time.time()})
    if os.path.exists(LAST_RUN) is False and load_json(old("last_run.json")):
        save_json(LAST_RUN, load_json(old("last_run.json")))
    for name in ("dashboard.json", "schedule.json"):   # or two copies would report as one PC
        with contextlib.suppress(OSError):
            os.remove(old(name))


def install():
    """Run by the setup program, as administrator. Leaves the previous version working if this one does not start."""
    import winreg
    if not (WINDOWS and INSTALLED and is_admin()):
        raise BackupError("Use the setup program to install.")
    private_folders()
    with contextlib.suppress(BackupError, OSError):
        bring_settings()
    for name in (TASK_NAME, TRAY_TASK):
        with contextlib.suppress(BackupError, OSError):
            remove_task(name)
    with contextlib.suppress(OSError), winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        for name in (APP, OLD_APP):
            with contextlib.suppress(OSError):
                winreg.DeleteValue(key, name)
    before, program = service_program(), subprocess.list2cmdline(self_command("service"))
    if not program.startswith('"'):
        program = f'"{self_command()[0]}" service'
    stop_service()
    if before:
        must("sc.exe", "config", SERVICE, "binPath=", program, "start=", "auto", "obj=", "LocalSystem")
    else:
        must("sc.exe", "create", SERVICE, "binPath=", program, "start=", "auto", "DisplayName=", APP)
    tool("sc.exe", "description", SERVICE, f"Backs up this PC. By {COMPANY}.")
    tool("sc.exe", "failure", SERVICE, "reset=", "86400", "actions=", "restart/60000/restart/60000/restart/300000")
    try:
        started = time.time()
        must("sc.exe", "start", SERVICE)
        for _ in range(60):
            time.sleep(1)
            status = load_json(STATUS)
            if status.get("beat", 0) > started and status.get("version") == VERSION and service_state() == 4:
                break
        else:
            raise BackupError("The service did not start.")
    except BackupError:
        with contextlib.suppress(BackupError):
            stop_service()
        if before and before != program:
            tool("sc.exe", "config", SERVICE, "binPath=", before)
            tool("sc.exe", "start", SERVICE)
        elif not before:
            tool("sc.exe", "delete", SERVICE)
        raise
    with winreg.CreateKey(winreg.HKEY_LOCAL_MACHINE, RUN_KEY) as key:
        winreg.SetValueEx(key, APP, 0, winreg.REG_SZ, f'"{self_command()[0]}" --tray')


def uninstall():
    """Settings and, above all, backups stay."""
    import winreg
    if not (WINDOWS and INSTALLED and is_admin()):
        raise BackupError("Use Windows Settings to uninstall.")
    stop_service()
    tool("sc.exe", "delete", SERVICE)
    with contextlib.suppress(OSError), winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        winreg.DeleteValue(key, APP)


# ---------------------------------------------------------------- tray

WINDOW_LOCK = os.path.join(USER_DIR, "window.lock")
SHOW_REQUEST = os.path.join(USER_DIR, "show-window")
TRAY_HINT = os.path.join(USER_DIR, "tray-hint-shown")


class OneWindow:
    """Opening the app again brings back the copy in the tray instead of starting a second."""

    def __init__(self):
        self.handle = None

    def claim(self):
        os.makedirs(USER_DIR, exist_ok=True)
        handle = open(WINDOW_LOCK, "a+")
        try:
            lock_file(handle)
        except OSError:
            handle.close()
            return False
        self.handle = handle
        with contextlib.suppress(OSError):
            os.remove(SHOW_REQUEST)
        return True

    def release(self):
        if self.handle:
            self.handle.close()
            self.handle = None


# The fox head of the SmartFox Solutions logo, on a 176 grid: its outline and its eye.
HEAD = (
    "132.6,170.9 132.1,170.5 128.7,165.8 125.3,159.7 123.8,156.3 122.5,152.6 121.5,148.8 120.1,139.5 "
    "120.0,135.7 119.7,133.1 120.0,131.1 120.0,127.8 120.5,122.5 121.7,114.4 123.9,103.2 124.4,99.2 "
    "123.5,96.0 120.7,92.6 118.4,90.4 115.1,87.9 112.1,86.0 110.0,84.2 113.0,83.2 120.0,83.0 126.4,83.3 "
    "127.6,82.6 124.8,80.0 122.5,78.7 118.2,77.0 112.9,75.8 108.8,75.2 101.1,74.8 97.1,74.8 84.8,75.5 "
    "76.7,75.4 68.3,74.7 62.5,73.7 56.2,72.3 50.6,70.8 49.2,70.2 47.6,69.8 39.5,66.5 29.3,61.3 28.8,61.7 "
    "30.7,66.7 33.3,71.5 35.5,74.5 37.7,76.7 39.8,78.0 41.8,78.8 50.0,80.8 64.4,83.2 73.5,85.2 77.1,86.2 "
    "80.7,87.5 84.6,89.6 86.3,91.5 88.1,94.9 89.4,100.7 89.6,103.0 89.6,113.5 89.2,119.5 88.3,126.3 "
    "87.9,126.8 87.2,125.5 83.3,109.3 80.5,101.1 80.0,99.9 78.4,97.3 75.8,95.5 72.5,94.2 67.4,93.0 54.2,90.8 "
    "43.9,88.8 35.7,86.5 30.9,84.6 28.3,83.1 24.5,80.1 21.4,76.3 19.2,72.8 17.7,70.0 15.7,65.6 13.7,60.1 "
    "11.0,50.1 10.2,46.0 9.5,41.8 9.9,39.8 10.7,39.6 23.1,39.2 71.3,38.8 73.3,38.5 76.2,36.0 79.4,34.2 "
    "82.3,33.2 87.4,32.1 95.9,31.5 103.2,31.5 106.0,31.2 115.9,31.1 123.3,30.8 134.3,29.6 134.5,28.9 "
    "134.0,28.4 129.0,26.3 128.7,25.4 134.6,20.8 138.4,17.1 141.9,12.9 144.0,9.7 145.6,6.5 146.4,5.4 "
    "147.3,5.5 148.3,7.7 149.0,10.6 149.0,15.8 148.0,21.2 147.7,23.8 149.5,22.8 150.6,21.9 151.7,20.9 "
    "154.5,17.7 159.0,11.3 162.8,4.5 163.7,5.3 165.3,11.2 166.0,16.7 166.3,20.9 166.4,29.7 166.0,38.2 "
    "164.9,46.8 162.9,55.1 162.7,58.4 163.0,63.6 163.8,70.0 166.1,82.9 166.4,85.4 166.4,93.5 165.2,101.6 "
    "164.3,105.8 161.5,114.8 159.8,118.9 158.4,121.5 156.2,124.8 150.3,132.5 146.4,137.0 144.5,138.6 "
    "144.9,136.0 148.0,127.7 148.5,125.5 147.7,125.5 145.7,128.1 143.2,131.9 140.8,136.0 137.5,142.4 "
    "136.5,144.6 135.2,148.3 134.4,151.2 133.6,155.4 133.0,162.5 133.7,170.6 133.5,171.1 133.1,171.2 ")
EYE = (
    "106.4,58.5 108.5,54.2 109.5,52.6 113.8,51.3 121.5,49.6 121.7,48.6 118.1,48.2 106.8,47.6 100.4,47.6 "
    "100.1,48.6 103.4,54.9 105.5,58.4 ")


def icon_image(size):
    """The app icon: the fox of the company logo. Needs Pillow, which comes with pystray.

    Small sizes are the fox alone, so it stays readable in the tray and the taskbar.
    """
    from PIL import Image, ImageDraw
    n, tile = 1024, size >= 48
    image = Image.new("RGBA", (n, n))
    if tile:
        ImageDraw.Draw(image).rounded_rectangle((24, 24, 1000, 1000), 220, fill="#101d36")
    grow = n / 176 * (0.76 if tile else 1.02)
    shape, colours = Image.new("L", (n, n)), ['#ff860b', '#fe8a14', '#fe982d', '#fea537', '#feac2d', '#ffb115']
    for points, fill in ((HEAD, 255), (EYE, 0)):
        points = [tuple(map(float, p.split(","))) for p in points.split()]
        ImageDraw.Draw(shape).polygon([(n / 2 + (x - 88) * grow, n / 2 + (y - 88) * grow) for x, y in points], fill=fill)
    # From deep orange at the neck to gold at the ears, at the slight tilt of the original.
    (ax, ay), (bx, by) = (56.4, 189.8), (16.9, 38.1)
    paint, pen, long = Image.new("RGB", (n, n)), None, (bx - ax) ** 2 + (by - ay) ** 2
    pen = ImageDraw.Draw(paint)
    for y in range(0, n, 4):
        for x in range(0, n, 32):
            gx, gy = (x + 16 - n / 2) / grow + 88, (y + 2 - n / 2) / grow + 88
            at = min(4.999, max(0, 5 * ((gx - ax) * (bx - ax) + (gy - ay) * (by - ay)) / long))
            pen.rectangle((x, y, x + 31, y + 3), fill=blend(colours[int(at)], colours[int(at) + 1], at % 1))
    image.paste(paint, (0, 0), shape)
    return image.resize((size, size), Image.LANCZOS)


def start_tray(send, busy):
    """Show the tray icon, or return None where that is not possible. Clicks go to send()."""
    if MAC:
        return None                   # the Mac menu bar cannot share a process with this window
    try:
        import pystray
        item, menu = pystray.MenuItem, pystray.Menu
        icon = pystray.Icon("pcbackup", icon_image(32), APP, menu(
            item("Open " + APP, lambda: send(("show",)), default=True),
            menu.SEPARATOR,
            item("Back up now", lambda: send(("backup",)), enabled=lambda _: not busy[0]),
            item("Stop", lambda: send(("stop",)), enabled=lambda _: busy[0]),
            menu.SEPARATOR,
            item("Quit", lambda: send(("quit",)))))
        icon.run_detached()
        return icon
    except Exception:                 # pystray missing, or a desktop without a tray
        return None


# ---------------------------------------------------------------- window

SPACE, PANEL, EDGE = "#0a1322", "#13203a", "#2b4168"
TEXT, DIM, FAINT = "#f2f5fb", "#9fb0cd", "#677a9c"
GLOW, GLOW_HOT = "#ff9447", "#ffbd8a"
SUN, GREEN, RED = "#ffd966", "#93e0c0", "#ff8fa3"


def find_logo():
    """logo.png beside the app, or one packed inside it."""
    beside = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
    for folder in (beside, getattr(sys, "_MEIPASS", beside)):
        path = os.path.join(folder, LOGO)
        if os.path.isfile(path):
            return path
    return None


def load_logo(width, height):
    """(PNG data, size, needs a light backing, main colour) or None. Needs Pillow."""
    path = find_logo()
    if not path:
        return None
    try:
        import io
        from PIL import Image
        logo = Image.open(path).convert("RGBA")
        logo = logo.crop(logo.getchannel("A").getbbox())
        logo.thumbnail((width, height), Image.LANCZOS)
        counts, dark, solid = {}, 0, 0
        data = logo.tobytes()
        for i in range(0, len(data), 4):
            red, green, blue, alpha = data[i:i + 4]
            if alpha < 128:
                continue
            solid += 1
            dark += 0.3 * red + 0.59 * green + 0.11 * blue < 95
            if max(red, green, blue) > 90 and max(red, green, blue) - min(red, green, blue) > 70:
                key = red >> 5, green >> 5, blue >> 5
                total = counts.setdefault(key, [0, 0, 0, 0])
                for k, value in enumerate((1, red, green, blue)):
                    total[k] += value
        colour = None
        if counts:
            n, *rgb = max(counts.values())
            colour = "#" + "".join(f"{v // n:02x}" for v in rgb)
        out = io.BytesIO()
        logo.save(out, "PNG")
        return out.getvalue(), logo.size, dark > solid * 0.25, colour
    except Exception:                 # a broken logo must never stop a backup
        return None


def use_accent(colour):
    """Take the buttons, ticks and flight trail from the logo, light enough to read on the dark sky."""
    global GLOW, GLOW_HOT

    def brightness(c):
        return 0.3 * int(c[1:3], 16) + 0.59 * int(c[3:5], 16) + 0.11 * int(c[5:7], 16)

    while brightness(colour) < 135:
        colour = blend(colour, "#ffffff", 0.1)
    GLOW, GLOW_HOT = colour, blend(colour, "#ffffff", 0.35)


def blend(a, b, amount):
    """The colour part of the way from a to b, as #rrggbb."""
    amount = min(1.0, max(0.0, amount))
    pairs = zip((int(a[i:i + 2], 16) for i in (1, 3, 5)), (int(b[i:i + 2], 16) for i in (1, 3, 5)))
    return "#" + "".join(f"{round(x + (y - x) * amount):02x}" for x, y in pairs)


class Planet:
    """A turning, lit, smooth-edged ball. Frames are drawn when first needed, then reused."""
    BINS, FRAMES = 240, 80            # the surface repeats three times around the ball

    def __init__(self, tk, radius):
        self.tk, self.frames, size = tk, {}, 2 * radius + 1
        self.size = size
        stops = ["#7a2413", "#b8401a", "#ea6a24", "#ffa052", "#ffe3bf"]
        shades = 32
        ramp = []
        for i in range(shades):
            place = i / (shades - 1) * (len(stops) - 1)
            k = min(int(place), len(stops) - 2)
            base = blend(stops[k], stops[k + 1], place - k)
            ramp.append([blend("#120d18", base, 0.08 + 0.97 * j / (shades - 1)) for j in range(shades)])
        self.ramp, self.rows = ramp, []
        for row in range(size):
            y = (row - radius) / radius
            half = math.sqrt(max(0.0, 1 - y * y))
            surface = []
            for b in range(self.BINS):
                lon = 2 * math.pi * b / self.BINS
                wave = 0.16 * math.sin(lon + 5 * y) + 0.07 * math.sin(2 * lon - 9 * y)
                value = 0.46 + 0.30 * math.sin(8 * (y + 0.6 * wave)) + 0.16 * math.sin(17 * y + 5 * wave)
                storm = math.hypot((lon - 2.6) * 0.42, (y - 0.3) * 2.6)
                if storm < 0.5:
                    value += (0.5 - storm) * 1.5
                surface.append(min(shades - 1, max(0, int(value * shades))))
            cells = []
            for col in range(size):
                x = (col - radius) / radius
                far = math.hypot(x, y)
                if (far - 1) * radius > 0.4:
                    continue
                z = math.sqrt(max(0.0, 1 - far * far))
                light = max(0.0, 0.62 * x - 0.48 * y + 0.62 * z)
                rim = max(0.0, (far - 1) * radius + 1.2) / 1.6       # 0 inside, 1 at the edge
                lon = math.asin(max(-1.0, min(1.0, x / half))) if half else 0.0
                cells.append((col, int(lon * 3 / (2 * math.pi) * self.BINS),
                              min(shades - 1, int(light * (1 - 0.6 * rim) * shades))))
            if cells:
                self.rows.append((row, cells[0][0], surface, [(b, l) for _, b, l in cells]))

    def frame(self, number):
        number %= self.FRAMES
        if number not in self.frames:
            image = self.tk.PhotoImage(width=self.size, height=self.size)
            shift, ramp, bins = number * self.BINS // self.FRAMES, self.ramp, self.BINS
            for row, first, surface, cells in self.rows:
                image.put("{" + " ".join([ramp[surface[(b + shift) % bins]][l] for b, l in cells]) + "}",
                          to=(first, row))
            self.frames[number] = image
        return self.frames[number]


def moon_image(tk, radius):
    size = 2 * radius + 1
    image = tk.PhotoImage(width=size, height=size)
    craters = [(-.3, -.25, .24), (.3, .1, .18), (-.1, .45, .2), (.35, -.45, .13), (-.6, .2, .12)]
    for row in range(size):
        for col in range(size):
            x, y = (col - radius) / radius, (row - radius) / radius
            far = math.hypot(x, y)
            if (far - 1) * radius > 0.4:
                continue
            light = max(0.0, 0.62 * x - 0.48 * y + 0.62 * math.sqrt(max(0.0, 1 - far * far)))
            dip = max([0.0] + [min(1.0, (c - math.hypot(x - a, y - b)) * radius / 2) for a, b, c in craters])
            image.put(blend("#0d1628", blend("#e4e9f2", "#9aa6bd", dip), 0.12 + 0.95 * light), to=(col, row))
    return image


def wants_motion():
    """False when Windows is set to show no animation effects."""
    if WINDOWS:
        import ctypes
        on = ctypes.c_int(1)
        with contextlib.suppress(Exception):
            ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(on), 0)
        return bool(on.value)
    return True


class Flight:
    """The header: a living sky, where progress is a ship flying from this PC to the backup."""
    HEIGHT = 200

    def __init__(self, tk, parent, scale, title_font, font, logo=None):
        self.logo = logo and (tk.PhotoImage(data=base64.b64encode(logo[0])), *logo[1:3])
        self.tk, self.s, self.fonts = tk, scale, (title_font, font)
        self.canvas = tk.Canvas(parent, height=self.px(self.HEIGHT), bg=SPACE, highlightthickness=0)
        self.planet, self.moon = Planet(tk, self.px(44)), moon_image(tk, self.px(24))
        self.nebula = self.paint_nebula()
        self.motion = wants_motion()
        self.at = self.goal = 0.0
        self.angle, self.circling, self.back = -0.6, False, False
        self.head, self.sub = APP, ""
        self.tick, self.stars, self.streak, self.landed = 0, [], None, None
        self.next_streak = 50
        self.canvas.bind("<Configure>", lambda _: self.draw())
        self.animate()

    def px(self, n):
        return round(n * self.s)

    def paint_nebula(self):
        """Soft clouds, painted small and enlarged. The right edge joins up with the left."""
        zoom = max(2, self.px(2))
        width, height = 480, self.px(self.HEIGHT) // zoom + 1
        small = self.tk.PhotoImage(width=width, height=height)
        for row in range(height):
            y, line = row / height, []
            for col in range(width):
                a = 2 * math.pi * col / width
                cloud = (math.sin(2 * a + 3 * y + math.sin(3 * a - 4 * y))
                         + 0.7 * math.sin(5 * a - 5 * y + 1.3 * math.sin(2 * a))
                         + 0.35 * math.sin(9 * a + 8 * y))
                amount = max(0.0, cloud + 0.35) / 2.4 * math.sin(math.pi * min(1, y * 1.02)) ** 0.8
                tint = blend("#1c4f94", "#b04a1e", 0.5 + 0.5 * math.sin(a + 2 * y))
                line.append(blend(SPACE, tint, 0.5 * amount))
            small.put("{" + " ".join(line) + "}", to=(0, row))
        self.nebula_width = width * zoom
        return small.zoom(zoom)

    def say(self, head, sub):
        if (head, sub) != (self.head, self.sub):
            self.head, self.sub = head, sub
            self.canvas.itemconfigure("head", text=head)
            self.canvas.itemconfigure("sub", text=sub)

    def launch(self, back):
        self.back, self.circling, self.at, self.goal, self.landed = back, True, 0.0, 0.0, None
        self.ship()

    def progress(self, fraction):
        self.circling, self.goal = False, min(1.0, fraction)

    def finish(self):
        self.circling, self.goal, self.landed = False, 1.0, 0

    def halt(self):
        self.circling, self.goal = False, self.at

    def ends(self):
        width = max(self.canvas.winfo_width(), self.px(600))
        return (self.px(88), self.px(100)), (width - self.px(76), self.px(92))

    def path(self, t):
        """Point and heading along the curve. A restore flies it the other way."""
        if self.back:
            t = 1 - t
        (ax, ay), (bx, by) = self.ends()
        ax, ay, bx, by = ax + self.px(42), ay - self.px(40), bx - self.px(27), by - self.px(22)
        cx, cy = (ax + bx) / 2, -self.px(18)
        x = (1 - t) ** 2 * ax + 2 * t * (1 - t) * cx + t * t * bx
        y = (1 - t) ** 2 * ay + 2 * t * (1 - t) * cy + t * t * by
        heading = math.atan2((1 - t) * (cy - ay) + t * (by - cy), (1 - t) * (cx - ax) + t * (bx - cx))
        return x, y, heading + (math.pi if self.back else 0)

    def draw(self):
        """Lay out the whole scene. Only needed at the start and when the window is resized."""
        c, width, height = self.canvas, self.canvas.winfo_width(), self.px(self.HEIGHT)
        c.delete("all")
        for i in range(width // self.nebula_width + 2):
            c.create_image(i * self.nebula_width - self.tick // 3 % self.nebula_width, 0,
                           image=self.nebula, anchor="nw", tags="nebula")
        home, moon = self.ends()
        self.middle = (home[0] + moon[0]) / 2
        sky, self.stars = random.Random(11), []
        for i in range(min(260, round(width / self.s * self.HEIGHT / 800))):
            depth = sky.choice((0.25, 0.25, 0.5, 0.5, 1.0))          # near stars drift faster
            size = max(1, self.px(2 if depth == 1 else 1))
            x, y = sky.uniform(0, width), sky.uniform(0, height)
            item = c.create_rectangle(x, y, x + size, y + size, width=0, fill=SPACE)
            self.stars.append([item, x, y, size, depth, sky.uniform(0, 6.3), sky.uniform(0.03, 0.11),
                               sky.choice(("#ffffff", "#cfe0ff", "#ffd9b8"))])
        self.twinkle(0)
        c.create_line(0, 0, 0, 0, fill=SPACE, width=self.px(2), tags="streak", state="hidden")
        c.create_image(*home, image=self.planet.frame(self.tick // 3), tags="planet")
        c.create_image(*moon, image=self.moon)
        c.create_text(home[0], self.px(184), text="This PC", fill=DIM, font=self.fonts[1])
        c.create_text(moon[0], self.px(184), text="Backup", fill=DIM, font=self.fonts[1])
        self.fox()
        if self.logo:
            image, (wide, tall), backing = self.logo
            if backing:               # dark lettering would vanish against the sky
                w, h = wide / 2 + self.px(10), tall / 2 + self.px(5)
                c.create_rectangle(self.middle - w, self.px(66) - h, self.middle + w, self.px(66) + h,
                                   fill="#f5f7fb", width=0)
            c.create_image(self.middle, self.px(66), image=image)
        else:
            c.create_text(self.middle, self.px(78), text=COMPANY, fill=GLOW_HOT,
                          font=(self.fonts[1][0], 11, "bold"))
        c.create_text(self.middle, self.px(112), text=self.head, fill=TEXT, font=self.fonts[0], tags="head")
        c.create_text(self.middle, self.px(144), text=self.sub, fill=DIM, font=self.fonts[1], tags="sub")
        self.ship()

    # The fox of the logo among the stars: nose, brow, ears, back, neck, throat, chin and jaw, and the eye.
    FOX = [(-33, -20), (-6, -21), (25, -35), (25, -27), (32, -35), (33, 0),
           (24, 21), (19, 35), (15, 5), (0, 16), (-26, -3), (7, -14)]
    FOX_LINES = [(i, (i + 1) % 11) for i in range(11)]

    def fox(self):
        x, y = self.ends()[1][0] - self.px(92), self.px(128)
        points = [(x + a * self.s, y + b * self.s) for a, b in self.FOX]
        for a, b in self.FOX_LINES:
            self.canvas.create_line(*points[a], *points[b], fill="#a35a2c", width=max(1, self.px(1)))
        self.fox_stars = []
        for a, b in points:
            r = self.px(3) / 2
            self.fox_stars.append(self.canvas.create_oval(a - r, b - r, a + r, b + r, width=0, fill=GLOW))

    def fox_twinkle(self):
        for i, item in enumerate(self.fox_stars):
            glow = 0.5 + 0.5 * math.sin(self.tick * 0.06 + i * 1.9)
            self.canvas.itemconfigure(item, fill=blend(GLOW, "#ffffff", glow))

    def twinkle(self, drift):
        c, width = self.canvas, self.canvas.winfo_width()
        (home, _), (moon, _) = self.ends()
        for star in self.stars:
            item, x, y, size, depth, phase, speed, colour = star
            if drift:
                x = star[1] = x - drift * depth if x > -size else width + size
                c.coords(item, x, y, x + size, y + size)
            glow = (0.35 + 0.6 * depth) * (0.62 + 0.38 * math.sin(phase + speed * self.tick))
            # Stars fade as they pass behind the words, so they never look like punctuation.
            edge = max(abs(x - self.middle) / self.px(200), abs(y - self.px(106)) / self.px(60))
            if y > self.px(170):
                edge = min(edge, min(abs(x - home), abs(x - moon)) / self.px(34))
            c.itemconfigure(item, fill=blend("#101c33", colour, glow * min(1.0, max(0.0, edge * 3 - 2.6))),
                            state="hidden" if edge < 0.9 else "normal")

    def shooting_star(self):
        c = self.canvas
        if self.streak is None:
            if self.tick >= self.next_streak:
                width = max(self.canvas.winfo_width(), 1)
                self.streak = [random.uniform(0.25, 0.95) * width, random.uniform(-10, 30) * self.s, 0]
            return
        x, y, age = self.streak
        life = 18
        if age >= life:
            c.itemconfigure("streak", state="hidden")
            self.streak, self.next_streak = None, self.tick + random.randint(70, 200)
            return
        step, tail = 13 * self.s, 46 * self.s * math.sin(math.pi * (age + 1) / (life + 1))
        hx, hy = x - step * age, y + step * 0.42 * age
        c.coords("streak", hx, hy, hx + tail, hy - tail * 0.42)
        c.itemconfigure("streak", state="normal",
                        fill=blend(SPACE, "#ffe9d4", 0.95 * math.sin(math.pi * (age + 1) / (life + 1))))
        self.streak[2] += 1

    def ship(self):
        c = self.canvas
        c.delete("ship")
        steps = 44
        for i in range(steps + 1):
            x, y, _ = self.path(i / steps)
            flown = i / steps <= self.at and self.at > 0
            size = self.px(3 if flown else 2) / 2
            # A pulse of light runs along the part already flown.
            pulse = max(0.0, math.sin(i * 0.35 - self.tick * 0.16)) ** 3 if self.motion else 0
            c.create_oval(x - size, y - size, x + size, y + size, width=0,
                          fill=blend(GLOW, "#ffffff", 0.8 * pulse) if flown else "#4d6690", tags="ship")
        if self.landed is not None and self.landed < 50 and self.at > 0.97:
            x, y = self.ends()[0 if self.back else 1]
            for late in (0, 14):
                age = self.landed - late
                if 0 <= age < 36:
                    r = self.px(44 if self.back else 24) + age * self.s * 1.1
                    c.create_oval(x - r, y - r, x + r, y + r, width=self.px(2), tags="ship",
                                  outline=blend(GLOW, SPACE, age / 36))
        if self.circling:             # still counting files: circle the starting point
            x, y = self.ends()[1 if self.back else 0]
            orbit = self.px(38 if self.back else 57)
            x, y = x + orbit * math.cos(self.angle), y + orbit * math.sin(self.angle)
            heading = self.angle + math.pi / 2
        else:
            x, y, heading = self.path(self.at)
            if self.motion:
                y += 1.6 * self.s * math.sin(self.tick * 0.07)

        def shape(points, fill):
            cos, sin = math.cos(heading), math.sin(heading)
            c.create_polygon([v for a, b in points for v in (
                x + self.s * (a * cos - b * sin), y + self.s * (a * sin + b * cos))],
                fill=fill, tags="ship")

        if self.circling or self.goal - self.at > 0.001:
            flame = 15 + 4 * math.sin(self.tick * 1.9) + 2 * math.sin(self.tick * 3.1)
            shape([(-7, -4), (-flame - 4, 0), (-7, 4)], "#ff8a3a")
            shape([(-7, -2), (-flame + 3, 0), (-7, 2)], "#fff0c9")
        shape([(-9, -8), (0, -3), (0, 3), (-9, 8), (-6, 0)], "#8fa6cf")
        shape([(13, 0), (6, -4), (-7, -4), (-7, 4), (6, 4)], "#f8fafd")

    def animate(self):
        self.canvas.after(40, self.animate)
        if not self.canvas.winfo_viewable() or not self.stars:
            return                    # minimised: use no processor time
        self.tick += 1
        moving = self.circling or self.landed is not None and self.landed < 50
        if self.circling:
            self.angle += 0.07
        elif abs(self.goal - self.at) > 0.0005:
            moving = True
            step = (self.goal - self.at) * 0.14
            self.at = self.goal if abs(self.goal - self.at) < 0.002 else self.at + step
        if self.landed is not None and self.at > 0.97:
            self.landed += 1
        if self.motion:
            if self.tick % 2 == 0:
                self.twinkle(0.5 * self.s)
                self.fox_twinkle()
            if self.tick % 3 == 0:
                number = self.tick // 3
                self.canvas.itemconfigure("planet", image=self.planet.frame(number))
                for i, item in enumerate(self.canvas.find_withtag("nebula")):
                    self.canvas.coords(item, i * self.nebula_width - number % self.nebula_width, 0)
            self.shooting_star()
        if moving or self.motion:
            self.ship()


def tick_box(tk, size, ticked):
    """A check box picture, drawn here because the theme's own one shows an X."""
    image = tk.PhotoImage(width=size + size // 2, height=size)
    marks = [((.22, .52), (.42, .72)), ((.42, .72), (.79, .28))]

    def distance(x, y, start, end):
        (ax, ay), (bx, by) = start, end
        t = ((x - ax) * (bx - ax) + (y - ay) * (by - ay)) / ((bx - ax) ** 2 + (by - ay) ** 2)
        t = min(1, max(0, t))
        return math.hypot(x - ax - t * (bx - ax), y - ay - t * (by - ay))

    for row in range(size):
        for col in range(size):
            x, y = (col + .5) / size, (row + .5) / size
            if ticked:
                near = min(distance(x, y, *m) for m in marks)
                colour = blend(SPACE, GLOW, (near - .075) * size + .5)
            else:
                colour = FAINT if min(row, col) < 1 or max(row, col) > size - 2 else PANEL
            image.put(colour, to=(col, row))
    return image


def borderless(win):
    """Drop the Windows frame but keep the taskbar button, and round the corners on Windows 11."""
    import ctypes
    from ctypes import wintypes
    user = ctypes.windll.user32
    user.GetParent.restype, user.GetParent.argtypes = wintypes.HWND, [wintypes.HWND]
    get, put = user.GetWindowLongW, user.SetWindowLongW
    get.argtypes, put.argtypes = [wintypes.HWND, ctypes.c_int], [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    win.update_idletasks()
    handle = user.GetParent(win.winfo_id())
    visible = win.state() != "withdrawn"
    style = get(handle, -20)
    wanted = style & ~0x80 | 0x40000          # not a tool window; show in the taskbar
    if style != wanted:
        win.withdraw()
        put(handle, -20, wanted)
        if visible:
            win.deiconify()
    with contextlib.suppress(Exception):
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            wintypes.HWND(handle), 33, ctypes.byref(ctypes.c_int(2)), 4)


def make_draggable(win, *widgets):
    grab = [0, 0]

    def press(event):
        grab[:] = event.x_root - win.winfo_x(), event.y_root - win.winfo_y()

    def drag(event):
        win.geometry(f"+{event.x_root - grab[0]}+{max(0, event.y_root - grab[1])}")

    for widget in widgets:
        widget.bind("<Button-1>", press)
        widget.bind("<B1-Motion>", drag)


def title_bar(tk, win, scale, font, on_close, title=APP, after="PC backup", main=True):
    """Our own top bar: fox, name and a close button. No minimise or maximise."""
    win.overrideredirect(True)
    win.configure(highlightthickness=1, highlightbackground=EDGE, highlightcolor=EDGE)
    bar = tk.Frame(win, bg=PANEL)
    bar.pack(fill="x")
    try:
        import io
        data = io.BytesIO()
        icon_image(round(20 * scale)).save(data, "PNG")
        icon = tk.PhotoImage(data=base64.b64encode(data.getvalue()))
    except ImportError:               # no Pillow: use the planet
        icon = Planet(tk, round(8 * scale)).frame(8)
    badge = tk.Label(bar, image=icon, bg=PANEL)
    badge.image = icon                # keep it alive
    badge.pack(side="left", padx=(round(14 * scale), round(8 * scale)), pady=round(8 * scale))
    name = tk.Label(bar, text=title, bg=PANEL, fg=TEXT, font=(font[0], 10, "bold"))
    name.pack(side="left")
    maker = tk.Label(bar, text=after, bg=PANEL, fg=DIM, font=font)
    maker.pack(side="left", padx=round(5 * scale))

    width, height, arm = round(48 * scale), round(34 * scale), 5 * scale
    cross = tk.Canvas(bar, width=width, height=height, bg=PANEL, highlightthickness=0, cursor="hand2")
    for way in (-1, 1):
        cross.create_line(width / 2 - arm, height / 2 - arm * way, width / 2 + arm, height / 2 + arm * way,
                          fill=DIM, width=max(1, round(1.6 * scale)), tags="x")
    cross.pack(side="right", fill="y")

    def look(back, front):
        cross.configure(bg=back)
        cross.itemconfigure("x", fill=front)

    def release(event):
        look(PANEL, DIM)
        if 0 <= event.x < width and 0 <= event.y < height:
            on_close()

    cross.bind("<Enter>", lambda _: look("#d63b3b", "#ffffff"))
    cross.bind("<Leave>", lambda _: look(PANEL, DIM))
    cross.bind("<ButtonRelease-1>", release)
    win.bind("<Alt-F4>", lambda _: (on_close(), "break")[1])
    make_draggable(win, bar, badge, name, maker)
    if main:
        win.after(10, lambda: borderless(win))
    return bar


def space_style(tk, ttk, win):
    """Colours and fonts for every control. Returns (scale, title font, text font, log font)."""
    from tkinter import font as tkfont
    scale = win.winfo_fpixels("1i") / 96
    families = set(tkfont.families())

    def first(*names):
        return next((n for n in names if n in families), tkfont.nametofont("TkDefaultFont").actual("family"))

    body = (first("Segoe UI", "Helvetica Neue", "Inter", "Noto Sans", "DejaVu Sans"), 10)
    title = (first("Bahnschrift", "Avenir Next", "Segoe UI", "Inter", "DejaVu Sans"), 21)
    mono = (first("Cascadia Mono", "Consolas", "Menlo", "DejaVu Sans Mono"), 9)
    win.configure(bg=SPACE)
    style = ttk.Style(win)
    style.theme_use("clam")           # the native themes ignore most colours
    style.configure(".", background=SPACE, foreground=TEXT, font=body, bordercolor=EDGE,
                    lightcolor=PANEL, darkcolor=PANEL, troughcolor=PANEL, focuscolor=GLOW)
    style.configure("Dim.TLabel", foreground=DIM)
    for kind in ("TEntry", "TSpinbox"):
        style.configure(kind, fieldbackground=PANEL, foreground=TEXT, insertcolor=TEXT, padding=5,
                        background=PANEL, arrowcolor=DIM, selectbackground=GLOW, selectforeground=SPACE)
        style.map(kind, bordercolor=[("focus", GLOW)], lightcolor=[("focus", GLOW)])
    style.configure("TButton", background=PANEL, padding=(12, 6), relief="flat")
    style.map("TButton", background=[("disabled", SPACE), ("active", EDGE)],
              foreground=[("disabled", FAINT)], bordercolor=[("focus", GLOW)])
    style.configure("Go.TButton", background=GLOW, foreground=SPACE, bordercolor=GLOW, lightcolor=GLOW,
                    darkcolor=GLOW, font=(body[0], 10, "bold"), focuscolor=SPACE)
    style.map("Go.TButton", background=[("disabled", PANEL), ("active", GLOW_HOT)],
              foreground=[("disabled", FAINT)],
              bordercolor=[("disabled", EDGE), ("focus", TEXT)],
              lightcolor=[("disabled", PANEL)], darkcolor=[("disabled", PANEL)])
    win.ticks = [tick_box(tk, round(15 * scale), on) for on in (False, True)]   # keep them alive
    style.element_create("Space.indicator", "image", win.ticks[0], ("selected", win.ticks[1]))
    style.layout("TCheckbutton", [("Checkbutton.focus", {"sticky": "nswe", "children": [
        ("Space.indicator", {"side": "left"}), ("Checkbutton.label", {"side": "left"})]})])
    style.map("TCheckbutton", background=[("active", SPACE)], foreground=[("active", GLOW_HOT)])
    style.configure("Vertical.TScrollbar", background=EDGE, troughcolor=PANEL, arrowcolor=DIM,
                    bordercolor=PANEL)
    style.map("Vertical.TScrollbar", background=[("disabled", PANEL), ("active", "#3d5a8c")])
    return scale, title, body, mono


class RestoreFrom:
    """A restore that stays signed in to the network share while it runs."""

    def __init__(self, source, to, hooks, password=None):
        self.source, self.to, self.hooks, self.password = source, to, hooks, password

    def run(self):
        with connected(self.source) if INSTALLED else contextlib.nullcontext():
            return Restore(self.source, self.to, password=self.password, **self.hooks).run()


def password_window(tk, ttk, parent, scale, font, question=None):
    """Ask for the password of a backup file. Without a question it is for a new one. Returns it, or None."""
    win, answer = tk.Toplevel(parent, bg=SPACE), []
    win.withdraw()
    win.title("Backup password")
    win.resizable(False, False)
    if WINDOWS:
        title_bar(tk, win, scale, font, win.destroy, "Backup password", "", main=False)
    else:
        win.transient(parent)
    box = ttk.Frame(win, padding=(20, 14, 20, 16))
    box.pack(fill="both", expand=True)
    box.columnconfigure(1, weight=1)
    ttk.Label(box, justify="left", wraplength=round(470 * scale), text=question or (
        "Choose a password for the backup file. You need it to restore on another PC, for example when this one is "
        "broken or stolen.\n\nWithout it nobody can open the backup, not even SmartFox. Keep it somewhere safe that is "
        "not only on this PC.")).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 12))
    values = []
    for row, label in enumerate(["Password"] if question else ["Password", "The same again"], 1):
        values.append(tk.StringVar(win))
        ttk.Label(box, text=label, style="Dim.TLabel").grid(row=row, column=0, sticky="w", padx=(0, 16), pady=5)
        field = ttk.Entry(box, textvariable=values[-1], show="\u2022", width=40)
        field.grid(row=row, column=1, sticky="ew", pady=5)
        if row == 1:
            first = field
    note = tk.Label(box, text="" if question else "At least 12 characters. A few random words work well.", bg=SPACE, fg=DIM,
                    font=font, anchor="w")
    note.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 4))

    def done(*_):
        given = values[0].get()
        if not question and len(given) < 12:
            note.configure(text="Use at least 12 characters.", fg=RED)
        elif given != values[-1].get():
            note.configure(text="The two passwords are different.", fg=RED)
        elif given:
            answer.append(given)
            win.destroy()

    buttons = ttk.Frame(box)
    buttons.grid(row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))
    ttk.Button(buttons, text="OK" if question else "Set password", style="Go.TButton", command=done).pack(side="left")
    ttk.Button(buttons, text="Cancel", command=win.destroy).pack(side="left", padx=8)
    win.bind("<Return>", done)
    win.update_idletasks()
    win.geometry(f"+{parent.winfo_rootx() + max(0, (parent.winfo_width() - win.winfo_reqwidth()) // 2)}"
                 f"+{parent.winfo_rooty() + round(150 * scale)}")
    win.deiconify()
    win.lift()
    win.grab_set()
    first.focus_force()
    parent.wait_window(win)
    return answer[0] if answer else None


def gui(hidden=False):
    import queue
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    if WINDOWS:
        import ctypes
        with contextlib.suppress(Exception):
            ctypes.windll.shcore.SetProcessDpiAwareness(1)

    only = OneWindow()
    if not only.claim():
        if not hidden:
            open(SHOW_REQUEST, "w").close()
        return 0

    saved = load_json(SETTINGS)
    events, cancel, busy, worker = queue.Queue(), threading.Event(), [False], [None]
    current = [None]                  # the backup or restore that is running
    locked = INSTALLED and not is_admin()      # settings for the whole PC are for administrators

    win = tk.Tk()
    win.withdraw()                    # shown once it is drawn, or never if it starts in the tray
    win.title(APP)
    if WINDOWS and getattr(sys, "frozen", False):
        with contextlib.suppress(tk.TclError):
            win.iconbitmap(default=sys.executable)
    win.update_idletasks()
    # The window cannot be resized, so on small or zoomed-in screens draw everything smaller.
    tall = 748
    pixel = max(0.75, min(max(1.0, win.winfo_fpixels("1i") / 96),
                          (win.winfo_screenheight() - 56) / tall))
    win.tk.call("tk", "scaling", pixel * 96 / 72)
    logo = load_logo(round(230 * pixel), round(38 * pixel))
    if logo and logo[3]:
        use_accent(logo[3])
    scale, title_font, body_font, log_font = space_style(tk, ttk, win)
    wide, tall = round(730 * scale), round(tall * scale)
    win.geometry(f"{wide}x{tall}+{max(0, (win.winfo_screenwidth() - wide) // 2)}"
                 f"+{max(0, (win.winfo_screenheight() - round(48 * scale) - tall) // 2)}")
    win.resizable(False, False)
    bar = title_bar(tk, win, scale, body_font, lambda: close()) if WINDOWS else None
    flight = Flight(tk, win, scale, title_font, body_font, logo)
    flight.canvas.pack(fill="x")
    if bar:
        make_draggable(win, flight.canvas)
    foot = tk.Frame(win, bg=PANEL)
    foot.pack(side="bottom", fill="x")

    def foot_text(text, side, link=None, colour=DIM):
        item = tk.Label(foot, text=text, bg=PANEL, fg=colour, font=body_font, pady=round(8 * scale))
        item.pack(side=side, padx=(round(20 * scale), 0) if side == "left" else (0, round(20 * scale)))
        if link:
            import webbrowser
            item.configure(cursor="hand2")
            item.bind("<Button-1>", lambda _: webbrowser.open(link))
            item.bind("<Enter>", lambda _: item.configure(fg=TEXT))
            item.bind("<Leave>", lambda _: item.configure(fg=colour))

    foot_text(PLACE, "left")
    foot_text(SITE, "right", f"https://{SITE}/", GLOW_HOT)
    foot_text(EMAIL, "right", f"mailto:{EMAIL}?subject={APP} help".replace(" ", "%20"), GLOW_HOT)
    foot_text(f"Need help? {PHONE}", "right", colour=TEXT)
    box = ttk.Frame(win, padding=(20, 8, 20, 10))
    box.pack(fill="both", expand=True)
    box.columnconfigure(1, weight=1)
    box.rowconfigure(8, weight=1)

    old_dest = saved.get("dest", "")
    new_dest = without_drive_letter(old_dest) if INSTALLED and not locked else old_dest
    dest = tk.StringVar(value=new_dest)
    exclude = tk.StringVar(value="; ".join(saved.get("exclude", [])))
    keep = tk.StringVar(value=str(saved.get("keep_days", 30)))
    verify = tk.BooleanVar(value=saved.get("verify", False))
    planned = load_json(SCHEDULE).get("time", "")
    at = tk.StringVar(value=planned if re.fullmatch(r"\d\d:\d\d", planned) else "20:00")
    status = tk.StringVar()

    def label(row, text):
        ttk.Label(box, text=text, style="Dim.TLabel").grid(row=row, column=0, sticky="w", padx=(0, 16), pady=5)

    label(0, "Back up to")
    where = ttk.Frame(box)
    where.grid(row=0, column=1, sticky="ew", pady=5)
    ttk.Entry(where, textvariable=dest).pack(fill="x")
    # The service has no share password of its own, so it needs one to reach a NAS.
    share_row = ttk.Frame(where)
    known = load_share() if INSTALLED and not locked else ("", "")
    share_user, share_password = tk.StringVar(value=known[0]), tk.StringVar(value=known[1])
    ttk.Label(share_row, text="NAS user name", style="Dim.TLabel").pack(side="left", padx=(0, 8))
    ttk.Entry(share_row, textvariable=share_user, width=20).pack(side="left", fill="x", expand=True)
    ttk.Label(share_row, text="Password", style="Dim.TLabel").pack(side="left", padx=8)
    ttk.Entry(share_row, textvariable=share_password, width=16, show="\u2022").pack(side="left")

    def share_fields(*_):
        if INSTALLED and not locked and dest.get().strip().startswith("\\\\"):
            share_row.pack(fill="x", pady=(8, 0))
        else:
            share_row.pack_forget()

    dest.trace_add("write", share_fields)
    share_fields()
    ttk.Button(box, text="Browse...", command=lambda: pick()).grid(row=0, column=2, padx=(8, 0))

    label(1, "What to back up")
    drives_frame = ttk.Frame(box)
    drives_frame.grid(row=1, column=1, columnspan=2, sticky="w", pady=5)
    ticks = {}
    for i, path in enumerate(dict.fromkeys(internal_drives() + saved.get("sources", []))):
        ticks[path] = tk.BooleanVar(value=path in (saved.get("sources") or default_sources(dest.get())))
        ttk.Checkbutton(drives_frame, text="Whole computer" if path == "/" else path,
                        variable=ticks[path]).grid(row=i // 4, column=i % 4, padx=(0, 14), sticky="w")

    def pick():
        chosen = filedialog.askdirectory(title="Where should the backup go?")
        if chosen:
            dest.set(without_drive_letter(os.path.normpath(chosen)) if INSTALLED else os.path.normpath(chosen))
            wanted = default_sources(chosen)
            for path, var in ticks.items():
                var.set(path in wanted)

    label(2, "Leave out")
    ttk.Entry(box, textvariable=exclude).grid(row=2, column=1, columnspan=2, sticky="ew", pady=5)
    example = "node_modules; C:\\Games; *.iso" if WINDOWS else "node_modules; /opt/games; *.iso"
    ttk.Label(box, text=f"Optional, separated by semicolons. Example: {example}",
              style="Dim.TLabel").grid(row=3, column=1, columnspan=2, sticky="w")

    label(4, "Old versions")
    old = ttk.Frame(box)
    old.grid(row=4, column=1, columnspan=2, sticky="w", pady=5)
    row4 = ttk.Frame(old)
    row4.pack(anchor="w")
    # On for a new PC. One that already backs up to a folder keeps doing that until someone changes it.
    single = tk.BooleanVar(value=saved.get("single", not saved.get("dest")))
    ttk.Checkbutton(old, text="Keep the backup in one compressed file with a password", variable=single).pack(anchor="w", pady=(8, 0))
    ttk.Label(row4, text="Keep for").pack(side="left")
    ttk.Spinbox(row4, from_=0, to=3650, width=5, textvariable=keep).pack(side="left", padx=6)
    ttk.Label(row4, text="days (0 = forever)").pack(side="left")
    ttk.Checkbutton(row4, text="Double-check every copy (slower)", variable=verify).pack(
        side="left", padx=(18, 0))

    label(5, "Every day at")
    row5 = ttk.Frame(box)
    row5.grid(row=5, column=1, sticky="ew", pady=5)
    ttk.Button(box, text="Alerts...", command=lambda: alerts_window(
        tk, ttk, win, scale, body_font)).grid(row=5, column=2, padx=(8, 0))
    ttk.Entry(row5, textvariable=at, width=7).pack(side="left")
    ttk.Button(row5, text="Turn on", command=lambda: set_schedule(at.get())).pack(side="left", padx=6)
    ttk.Button(row5, text="Turn off", command=lambda: set_schedule("off")).pack(side="left")

    ttk.Button(row5, text="Dashboard...", command=lambda: dashboard_window(
        tk, ttk, win, scale, body_font, reporter, link_status)).pack(side="right")

    row6 = ttk.Frame(box)
    row6.grid(row=6, column=0, columnspan=3, sticky="ew", pady=(14, 8))
    start_btn = ttk.Button(row6, text="Back up now", style="Go.TButton", command=lambda: start_backup())
    start_btn.pack(side="left")
    restore_btn = ttk.Button(row6, text="Restore...", command=lambda: start_restore())
    restore_btn.pack(side="left", padx=8)
    stop_btn = ttk.Button(row6, text="Stop", command=lambda: stop(), state="disabled")
    stop_btn.pack(side="left")
    if WINDOWS and not is_admin():
        ttk.Button(row6, text="Change settings" if INSTALLED else "Restart as administrator", command=lambda: elevate()).pack(side="right")

    if locked:
        def lock_up(parent):
            for item in parent.winfo_children():
                if item is not row6:
                    if item.winfo_class() != "TLabel":
                        with contextlib.suppress(tk.TclError):
                            item.configure(state="disabled")
                    lock_up(item)
        lock_up(box)

    log_frame = ttk.Frame(box)
    log_frame.grid(row=8, column=0, columnspan=3, sticky="nsew", pady=(4, 8))
    out = tk.Text(log_frame, height=8, wrap="word", state="disabled", relief="flat", borderwidth=0,
                  padx=12, pady=10, bg=PANEL, fg=TEXT, font=log_font, highlightthickness=1,
                  highlightbackground=EDGE, highlightcolor=EDGE, selectbackground=GLOW,
                  selectforeground=SPACE)
    scroll = ttk.Scrollbar(log_frame, command=out.yview)
    out.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    out.pack(side="left", fill="both", expand=True)
    for start, colour in (("Done", GREEN), ("FAILED", RED), ("SKIPPED", SUN), ("WARNING", SUN),
                          ("Note", DIM)):
        out.tag_configure(start, foreground=colour)
    ttk.Label(box, textvariable=status, width=1, style="Dim.TLabel").grid(
        row=9, column=0, columnspan=3, sticky="ew")

    def write(text):
        out.configure(state="normal")
        out.insert("end", text + "\n", re.match(r"\w*", text).group())
        out.see("end")
        out.configure(state="disabled")

    if new_dest != old_dest:
        write(f"Note: {old_dest[:2]} is a network drive that the backup service cannot see, so its real address is used now. "
              "Enter the user name and password of the NAS, then press Back up now.")

    def collect():
        sources = [p for p, var in ticks.items() if var.get()]
        if not sources:
            raise BackupError("Tick at least one drive to back up.")
        try:
            days = max(0, int(keep.get()))
        except ValueError:
            raise BackupError("'Keep for' needs a whole number of days.")
        return {"dest": dest.get().strip(), "sources": sources, "keep_days": days,
                "exclude": [p.strip() for p in exclude.get().split(";") if p.strip()],
                "verify": verify.get(), "single": single.get()}

    def ask_password(question=None):
        given = password_window(tk, ttk, win, scale, body_font, question)
        if given is None:
            raise BackupError("The backup file needs a password. Nothing was changed.")
        return given

    def check(cfg):
        if cfg["single"]:
            lock_for(den_path(cfg["dest"]), ask_password)
        backup_job(cfg)

    def launch(make_job, restoring=False, quiet=False):
        cancel.clear()
        flight.launch(restoring)
        flight.say("Restoring" if restoring else "Backing up", "Looking for files")
        hooks = {"log": lambda t: events.put(("log", t)), "cancel": cancel,
                 "progress": lambda d, t, s: events.put(("progress", d, t, s))}

        def work():
            job, status, reason, started = None, "failed", "", time.monotonic()
            try:
                job = current[0] = make_job(hooks)
                reporter.wake.set()
                code = job.run()
                status = "skipped" if code else "ok"
                events.put(("end", "Finished." if code == 0 else
                            "Finished, but some files were skipped. See below."))
            except Cancelled:
                status = "cancelled"
                events.put(("end", "Stopped. The next backup picks up where this one left off."))
            except BackupError as exc:
                reason = str(exc)
                events.put(("error", reason, quiet))
            except Exception as exc:
                reason = f"Something went wrong: {exc}"
                events.put(("error", reason, quiet))
            current[0] = None
            if not restoring and status != "cancelled":
                queue_report(status, reason, job, time.monotonic() - started)
            reporter.wake.set()
            if not restoring and status != "cancelled":
                for problem in send_alerts(status, reason, job):
                    events.put(("log", "WARNING: " + problem))

        busy[0] = True
        start_btn.configure(state="disabled")
        restore_btn.configure(state="disabled")
        stop_btn.configure(state="normal")
        worker[0] = threading.Thread(target=work, daemon=True)
        worker[0].start()
        if tray:
            tray.update_menu()

    def stop():
        if INSTALLED and not current[0]:
            with contextlib.suppress(OSError):
                ask_service("stop")
        cancel.set()

    def save_settings():
        """Check them, then save. Returns them."""
        cfg = collect()
        if INSTALLED:
            cfg["dest"] = without_drive_letter(cfg["dest"])
            dest.set(cfg["dest"])
            sign_in = share_user.get().strip(), share_password.get()
            if "@" in (share_of(cfg["dest"]) or ""):
                raise BackupError("That is a web folder, such as SharePoint. Backups need a NAS, a shared folder or a drive.")
            if share_of(cfg["dest"]) and not sign_in[0]:
                raise BackupError("Enter the user name and password for the NAS. Backups also run when nobody is signed "
                                  "in to Windows, so they cannot use your own connection to it.")
            with connected(cfg["dest"], sign_in):
                check(cfg)
            if share_of(cfg["dest"]):
                save_share(*sign_in)
        else:
            check(cfg)
        save_json(SETTINGS, cfg)
        return cfg

    def start_backup():
        if busy[0]:
            return
        try:
            if locked and not saved.get("dest") and not load_json(SETTINGS).get("dest"):
                raise BackupError("No backup is set up yet. Press Change settings first.")
            cfg = None if locked else save_settings()
            if INSTALLED:
                ask_service("run")
                flight.say("Backing up", "Asking the service to start")
                return
        except (BackupError, OSError) as exc:
            show_window()
            messagebox.showerror(APP, str(exc))
            return
        launch(lambda hooks: backup_job(cfg, **hooks))

    def start_restore():
        if locked:                    # the backup holds everyone's files
            elevate()
            return
        source, password = dest.get().strip(), None
        try:
            with connected(source):
                if source and single.get():
                    source = show(den_path(source))
                    found = os.path.isfile(source)
                else:
                    found = source and os.path.isdir(os.path.join(backup_root(source), "latest"))
            if not found:
                one = messagebox.askyesnocancel("Restore", "Is the backup one file that ends in .den?\n\nYes: choose the file.\n"
                                                           "No: choose its PC-Backup-... folder.")
                source = one is not None and (filedialog.askopenfilename(
                    title="Which backup?", filetypes=[("SmartFox Den backup", "*.den")]) if one else
                    filedialog.askdirectory(title="Which backup? Choose its PC-Backup-... folder"))
                if not source:
                    return
                source = os.path.normpath(source)
            if in_one_file(source):
                with connected(source):
                    try:
                        key_of(den_path(source))
                    except den_file.WrongPassword:
                        password = password_window(tk, ttk, win, scale, body_font, f"Password of {os.path.basename(source)}:")
                        if password is None:
                            return
                        key_of(den_path(source), password)
        except BackupError as exc:
            messagebox.showerror(APP, str(exc))
            return
        to = filedialog.askdirectory(title="Restore into which folder?")
        if to and messagebox.askokcancel(
                "Restore", f"Copy everything from the last backup into\n{os.path.normpath(to)}?\n\n"
                           "Files already there are left alone."):
            launch(lambda hooks: RestoreFrom(source, os.path.normpath(to), hooks, password), restoring=True)

    def set_schedule(when):
        try:
            if when != "off":
                save_settings()
            write(schedule(when))
        except (BackupError, OSError) as exc:
            messagebox.showerror(APP, str(exc))

    def elevate():
        import ctypes
        if busy[0] and (current[0] or not INSTALLED):
            messagebox.showinfo(APP, "Wait for the backup to finish, or stop it first.")
            return
        exe, *args = self_command()
        only.release()                # so the new copy can take over
        if ctypes.windll.shell32.ShellExecuteW(
                None, "runas", exe, subprocess.list2cmdline(args), None, 1) > 32:
            leave()
        else:
            only.claim()

    def show_window():
        win.deiconify()
        if WINDOWS:
            borderless(win)
        win.lift()
        win.focus_force()

    def tray_says(text):
        if tray:
            with contextlib.suppress(Exception):
                tray.notify(text, APP)

    def tray_update(text):
        if tray and tray.title != text:
            with contextlib.suppress(Exception):
                tray.title = text

    def poll():
        if os.path.exists(SHOW_REQUEST):          # the app was opened a second time
            with contextlib.suppress(OSError):
                os.remove(SHOW_REQUEST)
            show_window()
        with contextlib.suppress(queue.Empty):
            while True:
                kind, *data = events.get_nowait()
                if kind == "log":
                    write(data[0])
                elif kind == "show":
                    show_window()
                elif kind == "backup":
                    start_backup()
                elif kind == "remote":
                    if not busy[0]:
                        write(f"Started from the {COMPANY} dashboard.")
                        cfg = load_json(SETTINGS)
                        launch(lambda hooks, cfg=cfg: backup_job(cfg, **hooks), quiet=True)
                elif kind == "keep":
                    keep.set(data[0])
                elif kind == "stop":
                    stop()
                elif kind == "quit":
                    if quit_app():
                        return
                elif kind == "progress":
                    done, total, text = data
                    if total:
                        flight.progress(done / total)
                    if total > 1:
                        flight.say(f"{100 * done // total}%", f"{human(done)} of {human(total)}")
                        status.set(text)
                        tray_update(f"{APP} - {100 * done // total}%")
                    elif not total:
                        flight.say(flight.head, text)
                else:
                    busy[0] = False
                    start_btn.configure(state="normal")
                    restore_btn.configure(state="normal")
                    stop_btn.configure(state="disabled")
                    status.set("")
                    if kind == "end" and data[0].startswith("Finished"):
                        flight.finish()
                        flight.say("All files home" if flight.back else "Backup landed", data[0])
                    else:
                        flight.halt()
                        flight.say("Failed" if kind == "error" else "Stopped",
                                   "See the message below" if kind == "error" else
                                   "The next run picks up from here")
                    tray_update(APP)
                    if tray:
                        tray.update_menu()
                    if INSTALLED and len(data) > 1 and data[1] == "service":
                        continue      # its own messages and pop-up are shown already
                    if kind == "end" and win.state() == "withdrawn" and not INSTALLED and load_alerts()["popup"]:
                        tray_says(data[0].replace(" See below.", f" Open {APP} to see which."))
                    if kind == "error":
                        write("FAILED: " + data[0])
                        if data[1]:   # started from the dashboard, so nobody here is waiting
                            if load_alerts()["popup"]:
                                tray_says("Backup failed: " + data[0])
                            continue
                        show_window()
                        messagebox.showerror(APP, data[0])
        win.after(100, poll)

    def leave():
        cancel.set()
        if worker[0]:                 # let it tidy up its half-copied file
            worker[0].join(5)
        if tray:
            tray.stop()
        only.release()
        win.destroy()

    def quit_app():
        if not INSTALLED and load_link() and not messagebox.askokcancel(
                APP, "The dashboard cannot manage this PC until SmartFox Den is opened again. Quit?"):
            return False
        if busy[0] and (current[0] or not INSTALLED):
            show_window()
            if not messagebox.askokcancel(APP, "A backup or restore is running. Stop it and quit?"):
                return False
        leave()
        return True

    def close():
        if not tray:
            quit_app()
            return
        win.withdraw()
        if not os.path.exists(TRAY_HINT):
            tray_says("Still running here in the tray. Right-click the fox to quit.")
            with contextlib.suppress(OSError):
                open(TRAY_HINT, "w").close()

    tray = start_tray(events.put, busy)
    link_status = [""]

    def can():
        always = ["schedule", "keep_days"]
        return always + (["stop"] if busy[0] else [] if engine_busy() else ["run"])

    def do(kind, args):
        """A command from the dashboard. Runs on the reporter's thread."""
        if kind == "stop":
            cancel.set()
            return "Stopping"
        if kind == "run":
            if not load_json(SETTINGS).get("dest"):
                raise BackupError("No backup is set up on this PC yet.")
            events.put(("remote",))
            return "Started"
        if kind == "schedule":
            return remote_schedule(args)
        answer = remote_keep_days(args)
        events.put(("keep", str(args["days"])))
        return answer

    if INSTALLED:                     # the service does the talking
        reporter = types.SimpleNamespace(wake=threading.Event())
    else:
        reporter = Reporter(lambda: current[0], can, do, lambda text: link_status.__setitem__(0, text))

    seen = {"run": None, "lines": 0, "running": False, "missing": 0}
    note_file = os.path.join(USER_DIR, "note-shown.json")

    def watch():
        """Show what the service is doing."""
        now = load_json(STATUS)
        if time.time() - now.get("beat", 0) > 45:
            seen["missing"] += 1
            if seen["missing"] == 20:
                write("WARNING: the SmartFox Den service is not running, so no backups are being made. "
                      f"Restart the PC, or call {PHONE}.")
            win.after(1000, watch)
            return
        seen["missing"] = 0
        link_status[0] = now.get("link_status", "")
        if now["exe"] != self_command()[0] and now["version"] != VERSION and os.path.isfile(now["exe"]) and not current[0]:
            only.release()            # updated: carry on as the new version
            subprocess.Popen([now["exe"], *(["--tray"] if win.state() == "withdrawn" else [])], close_fds=True)
            leave()
            return
        running, lines = now["state"] == "running", now.get("lines", [])
        if not current[0]:
            if seen["run"] is None and not running:
                seen["run"], seen["lines"] = now["run"], len(lines)      # old news
            if now["run"] != seen["run"]:
                seen["run"], seen["lines"] = now["run"], 0
            if running and not seen["running"]:
                busy[0] = True
                start_btn.configure(state="disabled")
                restore_btn.configure(state="disabled")
                stop_btn.configure(state="normal")
                flight.launch(False)
                flight.say("Backing up", "Looking for files")
                if tray:
                    tray.update_menu()
            for line in lines[seen["lines"]:]:
                events.put(("log", line))
            seen["lines"] = len(lines)
            if running:
                events.put(("progress", now["done"], now["total"], now["text"]))
            elif seen["running"] or lines and lines[-1].startswith("FAILED") and busy[0]:
                result = load_json(LAST_RUN).get("result", "")
                if lines and lines[-1].startswith("Stopped"):
                    events.put(("end", "Stopped", "service"))
                elif result.startswith("failed"):
                    events.put(("error", "", "service"))
                else:
                    events.put(("end", "Finished." if result == "ok" else
                                "Finished, but some files were skipped.", "service"))
            seen["running"] = running
        note = now.get("note") or {}
        if note and note["id"] != load_json(note_file).get("id"):
            with contextlib.suppress(OSError):
                save_json(note_file, {"id": note["id"]})
            if time.time() - float(note["id"]) < 3 * 86400 and tray:
                with contextlib.suppress(Exception):
                    tray.notify(note["text"], f"{APP}: {note['title']}")
        win.after(700, watch)

    last = load_json(LAST_RUN)
    flight.say(APP, f"Last backup: {last['when']} ({last.get('result')})"[:70]
               if last.get("when") else "No backup yet. Choose where it should go.")
    for problem in last.get("alert_problems", []):
        write("WARNING: last time, " + problem)
    def follow():
        warning = follow_the_program()
        if warning:
            events.put(("log", warning))

    threading.Thread(target=follow, daemon=True).start()
    win.protocol("WM_DELETE_WINDOW", close)
    poll()
    if INSTALLED:
        watch()
    if not (hidden and tray):
        show_window()
    win.mainloop()


def alerts_window(tk, ttk, parent, scale, font):
    """Where alerts go and when to send them."""
    import queue
    cfg, answers = load_alerts(), queue.Queue()
    win = tk.Toplevel(parent, bg=SPACE)
    win.withdraw()
    win.title("Alerts")
    win.resizable(False, False)
    if WINDOWS:
        title_bar(tk, win, scale, font, win.destroy, "Alerts", "for backup jobs", main=False)
    else:
        win.transient(parent)
    box = ttk.Frame(win, padding=(20, 12, 20, 16))
    box.pack(fill="both", expand=True)
    box.columnconfigure(1, weight=1)
    values = {}

    def row(number, text):
        ttk.Label(box, text=text, style="Dim.TLabel").grid(row=number, column=0, sticky="w",
                                                           padx=(0, 16), pady=5)

    def tick(parent_frame, key, text):
        values[key] = tk.BooleanVar(win, value=cfg[key])
        ttk.Checkbutton(parent_frame, text=text, variable=values[key]).pack(side="left", padx=(0, 16))

    def entry(parent_frame, key, width=52, **options):
        values[key] = tk.StringVar(win, value=str(cfg[key]))
        return ttk.Entry(parent_frame, textvariable=values[key], width=width, **options)

    def hint(number, text):
        ttk.Label(box, text=text, style="Dim.TLabel").grid(row=number, column=1, sticky="w")

    row(0, "Tell me when")
    when = ttk.Frame(box)
    when.grid(row=0, column=1, sticky="w")
    ttk.Label(when, text="A backup fails (always), and also:").pack(side="left", padx=(0, 12))
    tick(when, "on_skipped", "Files were skipped")
    tick(when, "on_ok", "All went fine")
    row(1, "On this PC")
    here = ttk.Frame(box)
    here.grid(row=1, column=1, sticky="w")
    tick(here, "popup", "Show a pop-up by the clock")

    row(2, "Chat link")
    entry(box, "webhook").grid(row=2, column=1, sticky="ew", pady=(14, 5))
    hint(3, "Optional. A Teams, Slack or Discord webhook link.")

    row(4, "Email to")
    entry(box, "to").grid(row=4, column=1, sticky="ew", pady=(14, 5))
    hint(5, "Optional. Separate several addresses with commas.")
    row(6, "From")
    entry(box, "from").grid(row=6, column=1, sticky="ew", pady=5)
    row(7, "Mail server")
    server = ttk.Frame(box)
    server.grid(row=7, column=1, sticky="ew", pady=5)
    entry(server, "server", 36).pack(side="left", fill="x", expand=True)
    ttk.Label(server, text="Port").pack(side="left", padx=(12, 6))
    entry(server, "port", 6).pack(side="left")
    row(8, "Sign-in name")
    entry(box, "user").grid(row=8, column=1, sticky="ew", pady=5)
    row(9, "Password")
    entry(box, "password", show="\u2022").grid(row=9, column=1, sticky="ew", pady=5)
    hint(10, "Gmail and some others need an app password, not your normal one.")

    note = tk.Label(box, text="", bg=SPACE, fg=DIM, font=font, anchor="w", justify="left",
                    wraplength=round(560 * scale), height=2)
    note.grid(row=11, column=0, columnspan=2, sticky="ew", pady=(10, 4))

    def collect():
        new = {key: var.get().strip() if isinstance(var, tk.StringVar) else var.get()
               for key, var in values.items()}
        new["password"] = values["password"].get()
        try:
            new["port"] = int(new["port"])
        except ValueError:
            raise BackupError("The port should be a number, usually 587.")
        check_alerts(new)
        return new

    def save():
        try:
            save_alerts(collect())
        except (BackupError, OSError) as exc:
            note.configure(text=str(exc), fg=RED)
            return
        win.destroy()

    def test():
        try:
            new = collect()
        except BackupError as exc:
            note.configure(text=str(exc), fg=RED)
            return
        if not (new["webhook"] or new["to"] or new["popup"]):
            note.configure(text="Choose at least one place to send alerts.", fg=RED)
            return
        note.configure(text="Sending a test...", fg=DIM)
        test_btn.configure(state="disabled")
        threading.Thread(target=lambda: answers.put(send_alerts("test", cfg=new, unattended=True)),
                         daemon=True).start()
        wait()

    def wait():
        if not win.winfo_exists():
            return
        try:
            problems = answers.get_nowait()
        except queue.Empty:
            win.after(150, wait)
            return
        test_btn.configure(state="normal")
        note.configure(text="\n".join(problems) or "Test sent. Check that it arrived, then press Save.",
                       fg=RED if problems else GREEN)

    buttons = ttk.Frame(box)
    buttons.grid(row=12, column=0, columnspan=2, sticky="ew", pady=(6, 0))
    ttk.Button(buttons, text="Save", style="Go.TButton", command=save).pack(side="left")
    test_btn = ttk.Button(buttons, text="Send a test", command=test)
    test_btn.pack(side="left", padx=8)
    ttk.Button(buttons, text="Cancel", command=win.destroy).pack(side="left")
    present(win, parent)


def dashboard_window(tk, ttk, parent, scale, font, reporter, link_status):
    """Connect this PC to the web dashboard, or disconnect it."""
    import queue
    answers = queue.Queue()
    win = tk.Toplevel(parent, bg=SPACE)
    win.withdraw()
    win.title("Dashboard")
    win.resizable(False, False)
    if WINDOWS:
        title_bar(tk, win, scale, font, win.destroy, "Dashboard", "manage this PC from the web", main=False)
    else:
        win.transient(parent)
    box = ttk.Frame(win, padding=(20, 14, 20, 16))
    box.pack(fill="both", expand=True)
    box.columnconfigure(1, weight=1)
    wrap = round(500 * scale)

    def text(row, words, style="TLabel", pady=4):
        item = ttk.Label(box, text=words, style=style, wraplength=wrap, justify="left")
        item.grid(row=row, column=0, columnspan=2, sticky="w", pady=pady)
        return item

    allowed = ("It can see this PC's name, backup settings and results. It can start or stop a backup, "
               "change the daily time, and change how long old versions are kept (7 days or more). It can restore "
               "files into a new folder on this PC, and sees names only of folders someone opens for that.\n"
               "It cannot see what is in files, or change what is backed up, where to, or the password.")
    note = tk.Label(box, text="", bg=SPACE, fg=DIM, font=font, anchor="w", justify="left", wraplength=wrap,
                    height=2)
    note.grid(row=8, column=0, columnspan=2, sticky="ew", pady=(8, 2))
    buttons = ttk.Frame(box)
    buttons.grid(row=9, column=0, columnspan=2, sticky="ew", pady=(6, 0))
    link = load_link()
    if link:
        text(0, f"Connected as a computer of {link['client']}")
        text(1, link["url"], "Dim.TLabel")
        text(2, allowed, "Dim.TLabel", 10)
        if link_status[0]:
            note.configure(text=link_status[0], fg=SUN)

        def leave():
            disconnect_dashboard()
            with contextlib.suppress(BackupError, OSError):
                start_with_windows(False)
            win.destroy()

        ttk.Button(buttons, text="Disconnect", command=leave).pack(side="left")
        ttk.Button(buttons, text="Close", command=win.destroy).pack(side="left", padx=8)
    else:
        address, code = tk.StringVar(win), tk.StringVar(win)
        startup = tk.BooleanVar(win, value=True)
        for row, label, value in ((0, "Address", address), (1, "Code", code)):
            ttk.Label(box, text=label, style="Dim.TLabel").grid(row=row, column=0, sticky="w",
                                                                padx=(0, 16), pady=5)
            ttk.Entry(box, textvariable=value, width=48).grid(row=row, column=1, sticky="ew", pady=5)
        text(2, "Both come from \"Add computers\" in the dashboard.", "Dim.TLabel")
        if WINDOWS and not INSTALLED:
            ttk.Checkbutton(box, text="Start in the tray when I sign in to Windows, so it can be managed",
                            variable=startup).grid(row=3, column=0, columnspan=2, sticky="w", pady=(12, 4))
        text(4, allowed, "Dim.TLabel", 10)

        def connect():
            if not address.get().strip() or not code.get().strip():
                note.configure(text="Fill in the address and the code.", fg=RED)
                return
            go.configure(state="disabled")
            note.configure(text="Connecting...", fg=DIM)
            where, secret, boot = address.get(), code.get(), startup.get()

            def work():
                try:
                    client = connect_dashboard(where, secret)
                except (BackupError, OSError, KeyError) as exc:
                    answers.put((False, str(exc)))
                    return
                said = f"Connected as a computer of {client}."
                if boot:
                    try:
                        start_with_windows(True)
                    except (BackupError, OSError):
                        said += " Windows refused to start it at sign-in, so open it yourself after a restart."
                reporter.wake.set()
                answers.put((True, said))

            threading.Thread(target=work, daemon=True).start()
            wait()

        def wait():
            if not win.winfo_exists():
                return
            try:
                ok, said = answers.get_nowait()
            except queue.Empty:
                win.after(150, wait)
                return
            note.configure(text=said, fg=GREEN if ok else RED)
            if ok:
                go.pack_forget()
                cancel.configure(text="Close")
            else:
                go.configure(state="normal")

        go = ttk.Button(buttons, text="Connect", style="Go.TButton", command=connect)
        go.pack(side="left", padx=(0, 8))
        cancel = ttk.Button(buttons, text="Cancel", command=win.destroy)
        cancel.pack(side="left")
    present(win, parent)


def present(win, parent):
    """Show a small window in the middle of the main one, in front, until it is closed."""
    win.bind("<Escape>", lambda _: win.destroy())
    win.update_idletasks()
    x = parent.winfo_rootx() + (parent.winfo_width() - win.winfo_reqwidth()) // 2
    y = parent.winfo_rooty() + (parent.winfo_height() - win.winfo_reqheight()) // 2
    win.geometry(f"+{max(0, x)}+{max(0, y)}")
    win.deiconify()
    win.lift(parent)
    win.focus_force()
    win.grab_set()


# ---------------------------------------------------------------- command line

def typed_password(question=None):
    """For the command line. question: asked once; without one it is for a new password, asked twice."""
    import getpass
    given = os.environ.get("DEN_PASSWORD")
    if given:
        return given
    if question:
        return getpass.getpass(question)
    print("Nobody can open the backup file without its password. Keep it somewhere safe, and not only on this PC.")
    first = getpass.getpass("New password for the backup file: ")
    if first != getpass.getpass("The same again: "):
        raise BackupError("The two passwords are different.")
    return first


def lock_for(path, ask):
    """Make sure this PC has the key of its backup file. ask(question or None) gives a password."""
    saved, _ = load_lock()
    if os.path.exists(path):
        lock = den_file.read_lock(path)
        if not saved or saved["id"] != lock["id"]:
            save_lock(lock, den_file.unlock(lock, ask(f"{os.path.basename(path)} is already there. Its password: ")))
    elif not saved:
        password = ask(None)
        if len(password) < 12:
            raise BackupError("Use at least 12 characters for the password.")
        save_lock(*den_file.new_lock(password))


def engine_args(cfg):
    return {"dest": cfg.get("dest"), "sources": cfg.get("sources"),
            "keep_days": cfg.get("keep_days", 30), "excludes": cfg.get("exclude", []),
            "verify": cfg.get("verify", False)}


def main():
    parser = argparse.ArgumentParser(prog="smartfox-den", description="Back up this PC to a location you choose.")
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("run", help="back up now; options you leave out come from the saved settings")
    p.add_argument("--dest", help="existing folder, drive or \\\\server\\share to back up to")
    p.add_argument("--source", action="append", help="drive or folder (repeatable; default: all internal drives)")
    p.add_argument("--exclude", action="append", help="name or path pattern to leave out (repeatable)")
    p.add_argument("--keep-days", type=int, help="days to keep old versions (default 30, 0 = forever)")
    p.add_argument("--verify", action="store_true", default=None, help="read every copy back and compare")
    p.add_argument("--single", action="store_true", default=None, help="keep everything in one compressed, encrypted file")
    p.add_argument("--dry-run", action="store_true", help="only show what would be copied")
    p = sub.add_parser("restore", help="copy files back out of the last backup")
    p.add_argument("--dest", help="where the backup is (default: saved location)")
    p.add_argument("--to", required=True, help="folder to restore into")
    p.add_argument("--only", default="", help="restore one folder or file, for example C/Users/me")
    p.add_argument("--when", default="", help="as it was after an earlier backup, named like its log: 2026-12-15_200000")
    p.add_argument("--overwrite", action="store_true", help="replace files that already exist")
    p = sub.add_parser("connect", help="connect this PC to the web dashboard")
    p.add_argument("address", help="dashboard address, https://...")
    p.add_argument("code", help="code from Add computers")
    sub.add_parser("test-alert", help="send a test alert")
    p = sub.add_parser("schedule", help="back up every day")
    p.add_argument("time", help="HH:MM, or off")
    for name in ("service", "install", "uninstall", "check"):
        sub.add_parser(name, help="used by the setup program")
    parser.add_argument("--tray", action="store_true", help="start hidden in the tray")
    args = parser.parse_args()
    if not args.command:
        return gui(args.tray)
    if args.command == "check":       # setup asks a new version whether it runs at all
        return 0
    if args.command == "service":
        return serve()
    if args.command in ("install", "uninstall"):
        try:
            install() if args.command == "install" else uninstall()
            return 0
        except (BackupError, OSError) as exc:
            with contextlib.suppress(OSError), open(os.path.join(DATA or USER_DIR, "install-error.txt"), "w") as f:
                f.write(str(exc))
            return 1

    if sys.stdout:                    # file names the console cannot show must not stop a backup
        sys.stdout.reconfigure(errors="replace")
    cancel = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: cancel.set())
    signal.signal(signal.SIGTERM, lambda *_: cancel.set())
    try:
        if args.command == "connect":
            print(f"Connected as a computer of {connect_dashboard(args.address, args.code)}.")
            start_with_windows(True)
            return 0
        if args.command == "test-alert":
            cfg = load_alerts()
            check_alerts(cfg)
            problems = send_alerts("test", cfg=cfg, unattended=True)
            print("\n".join(problems) or "Test sent.")
            return 2 if problems else 0
        if args.command == "schedule":
            print(schedule(args.time))
            return 0
        cfg = load_json(SETTINGS)
        if args.command == "restore":
            if not (args.dest or cfg.get("dest")):
                raise BackupError("Say where the backup is with --dest.")
            place, password = args.dest or place_of(cfg), None
            if in_one_file(place):
                try:
                    key_of(den_path(place))
                except den_file.WrongPassword:
                    password = typed_password("Password of the backup file: ")
            return Restore(place, args.to, args.only, args.overwrite, args.when, password=password, cancel=cancel).run()
        if args.dest:
            args.dest = os.path.abspath(args.dest)
            if args.dest != cfg.get("dest") and not args.source:
                cfg.pop("sources", None)       # new location: work out the drives again
        if args.source:
            args.source = [os.path.abspath(s) for s in args.source]
        for key, value in (("dest", args.dest), ("sources", args.source), ("exclude", args.exclude),
                           ("keep_days", args.keep_days), ("verify", args.verify), ("single", args.single)):
            if value is not None:
                cfg[key] = value
        if cfg.get("single"):
            lock_for(den_path(cfg.get("dest") or ""), typed_password)
        if args.dry_run:
            return backup_job(cfg, dry_run=True, cancel=cancel).run()
        job, started = None, time.monotonic()

        def stop(kind, _):
            cancel.set()
            return "Stopping"

        reporter = Reporter(lambda: job, lambda: ["stop"], stop) if load_link() else None

        def report(status, reason=""):
            if reporter:
                if status != "cancelled":
                    queue_report(status, reason, job, time.monotonic() - started)
                reporter.finish()

        try:
            job = backup_job(cfg, cancel=cancel)
            save_json(SETTINGS, {**cfg, "sources": job.sources + job.missing})
            code = job.run()
        except Cancelled:
            report("cancelled")
            raise
        except Exception as exc:
            report("failed", str(exc))
            if job is None:           # it never started, so nothing else recorded this
                with contextlib.suppress(OSError):
                    save_json(LAST_RUN, {"when": dt.datetime.now().isoformat(" ", "minutes"),
                                         "result": f"failed: {exc}"})
            print(*send_alerts("failed", str(exc), job, unattended=True), sep="\n", end="")
            raise
        report("skipped" if code else "ok")
        for problem in send_alerts("skipped" if code else "ok", "", job, unattended=True):
            print(problem)
        return code
    except Cancelled:
        print("Stopped. The next backup picks up where this one left off.")
        return 2
    except BackupError as exc:
        print(f"FAILED: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
