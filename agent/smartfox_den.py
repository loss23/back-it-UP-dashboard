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
import stat
import subprocess
import sys
import threading
import time

WINDOWS = os.name == "nt"
MAC = sys.platform == "darwin"
PREFIX = "PC-Backup-"
MARKER = "pcbackup.json"
STAMP = "%Y-%m-%d_%H%M%S"
CHUNK = 4 * 1024 * 1024
SPARE_BYTES = 500 * 1024 * 1024       # always leave this much free on the destination
MTIME_SLACK = 2.0                     # FAT/exFAT drives store times in 2-second steps
APP = "SmartFox Den"
VERSION = "1.2.0"
COMPANY = "SmartFox Solutions"
PLACE = "Decatur, Alabama"
PHONE, EMAIL, SITE = "256-301-9993", "support@smartfox.us", "smartfox.us"
LOGO = "logo.png"                 # put the company logo beside the app under this name
TASK_NAME = "PC Backup"           # folder and task names predate the app name; keep them

HOME_DIR = os.path.join(os.path.expanduser("~"), ".pcbackup")
SETTINGS = os.path.join(HOME_DIR, "settings.json")
LAST_RUN = os.path.join(HOME_DIR, "last_run.json")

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


class BackupError(Exception):
    """Stops the whole run. Problems with single files are logged and skipped instead."""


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
    with open(path + ".new", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(path + ".new", path)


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
    os.makedirs(HOME_DIR, exist_ok=True)
    handle = open(os.path.join(HOME_DIR, "lock"), "a+")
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
    os.makedirs(HOME_DIR, exist_ok=True)
    with open(os.path.join(HOME_DIR, "lock"), "a+") as handle:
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
        self.log(f"SKIPPED {show(path)}: {reason}", screen=self.errors <= 20)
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
        path = os.path.normcase(show(entry.path))
        for pattern in self.patterns:
            if fnmatch.fnmatchcase(path if os.sep in pattern else name, pattern):
                return True
        # Never back up a backup.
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
                            self.log(f"ONLINE-ONLY {show(entry.path)}", screen=False)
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
            with open(src, "rb") as fin, open(temp, "wb") as fout:
                while True:
                    self.check_cancel()
                    block = fin.read(CHUNK)
                    if not block:
                        break
                    fout.write(block)
                    if digest:
                        digest.update(block)
                    self.done_bytes += len(block)
                    self.tick(show(src))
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


class Backup(Job):
    def __init__(self, dest, sources=None, keep_days=30, dry_run=False, excludes=(), **kw):
        super().__init__(list(ALWAYS_SKIP) + list(excludes), **kw)
        if not dest:
            raise BackupError("Choose where the backup should go first.")
        if not os.path.isdir(dest):
            raise BackupError(f"Cannot find {dest}. Is the drive connected?")
        self.root = backup_root(dest)
        self.latest = os.path.join(self.root, "latest")
        self.temp = os.path.join(self.root, "partial.tmp")
        self.keep_days = keep_days
        self.dry_run = dry_run
        self.stamp = dt.datetime.now().strftime(STAMP)
        self.history = os.path.join(self.root, "history", self.stamp)

        self.sources, self.missing = [], []
        for source in sorted(set(sources or default_sources(dest)), key=len):
            if not os.path.isdir(source):
                self.missing.append(source)
                continue
            if contains(show(self.root), source):
                raise BackupError(f"{source} is inside the backup itself.")
            if not any(contains(s, source) for s in self.sources):
                self.sources.append(source)
        if not self.sources:
            raise BackupError(f"Cannot find {', '.join(self.missing)}, which is set to be backed up.")

    def run(self):
        with single_run(), stay_awake():
            if self.dry_run:
                return self._run()
            try:
                os.makedirs(os.path.join(self.root, "logs"), exist_ok=True)
                save_json(os.path.join(self.root, MARKER),
                          {"computer": platform.node(), "version": 1})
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
                with contextlib.suppress(OSError):
                    self.logfile.close()
                self.logfile = None
                with contextlib.suppress(OSError):
                    os.remove(self.temp)
                with contextlib.suppress(OSError):
                    save_json(LAST_RUN, {
                        "when": dt.datetime.now().isoformat(" ", "minutes"), "result": outcome,
                        "copied": self.copied, "skipped": self.errors, "dest": show(self.root)})

    def _run(self):
        self.log("Backing up " + ", ".join(self.sources) + " to " + show(self.root))
        for source in self.missing:    # one unplugged drive should not stop the others
            self.problem(source, OSError("not connected; its existing backup was kept"))
        for drive in internal_drives():
            if not any(contains(s, drive) or contains(drive, s) for s in self.sources):
                self.log(f"Note: {drive} is not included.")
        if os.stat(self.root if os.path.isdir(self.root) else os.path.dirname(self.root)).st_dev \
                in [os.stat(s).st_dev for s in self.sources]:
            self.log("WARNING: the backup is on the same drive as the files. "
                     "If that drive fails, both are lost.")
        if not is_admin():
            self.log("Note: not running as administrator, so other users' files and some "
                     "system files will be skipped.")

        self.log("Looking for new and changed files...")
        self.quiet = True
        files = changed = 0
        for source in self.sources:
            top, mirror = long_path(source), os.path.join(self.latest, mirror_name(source))
            for rel, found, _ in self.walk(top):
                try:
                    old = self.listing(os.path.join(mirror, rel))
                except OSError:
                    old = {}
                files += len(found)
                for name, info in found.items():
                    if not self.same(old.get(os.path.normcase(name)), info):
                        changed += 1
                        self.total_bytes += info.st_size
                self._scan_tick(files)
        self.quiet = False

        base = self.root if os.path.isdir(self.root) else os.path.dirname(self.root)
        free = shutil.disk_usage(base).free
        self.log(f"{files:,} files found, {changed:,} to copy ({human(self.total_bytes)}). "
                 f"{human(free)} free.")
        short = self.total_bytes + SPARE_BYTES - free
        if short > 0:
            raise BackupError(f"Not enough space: free up {human(short)} on the destination, "
                              "or exclude some folders. Nothing was changed.")
        if self.dry_run:
            self.log("Dry run: nothing was copied.")
            return 0

        for source in self.sources:
            self._mirror(long_path(source), os.path.join(self.latest, mirror_name(source)),
                         mirror_name(source))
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
                shutil.rmtree(os.path.join(base, name), onerror=force)


class Restore(Job):
    def __init__(self, dest, to, only="", overwrite=False, **kw):
        super().__init__(**kw)
        self.root = backup_root(dest)
        latest = os.path.join(self.root, "latest")
        self.top = os.path.join(latest, os.path.normpath(only)) if only else latest
        self.only = os.path.normpath(only) if only else ""
        self.to, self.overwrite, self.kept = to, overwrite, 0
        if not os.path.isdir(latest):
            raise BackupError(f"No backup found in {dest}.")
        if not contains(show(latest), show(self.top)) or not os.path.isdir(self.top):
            raise BackupError(f"{only} is not a folder in the backup.")
        if contains(show(self.root), to):
            raise BackupError("Restore to a folder outside the backup.")

    def run(self):
        with single_run(), stay_awake():
            self.log(f"Restoring {show(self.top)} to {self.to}")
            self.quiet = True
            for _, files, _ in self.walk(self.top):
                self.total_bytes += sum(i.st_size for i in files.values())
            self.quiet = False
            target_top = long_path(os.path.join(self.to, self.only))
            os.makedirs(target_top, exist_ok=True)
            short = self.total_bytes - shutil.disk_usage(target_top).free
            if short > 0 and not self.overwrite:
                raise BackupError(f"Not enough space: {human(short)} more is needed.")
            for rel, files, _ in self.walk(self.top):
                folder = os.path.join(target_top, rel) if rel else target_top
                try:
                    os.makedirs(folder, exist_ok=True)
                except OSError as exc:
                    self.problem(folder, exc)
                    continue
                for name, info in files.items():
                    target = os.path.join(folder, name)
                    temp = os.path.join(folder, ".pcbackup-partial.tmp")
                    if os.path.lexists(target) and not self.overwrite:
                        self.kept += 1
                        continue
                    try:
                        self.copy(os.path.join(self.top, rel, name), temp, info)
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


def powershell(script):
    script = "$ErrorActionPreference = 'Stop'\n$ProgressPreference = 'SilentlyContinue'\n" + script
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, creationflags=0x08000000)
    if done.returncode:
        raise BackupError("Windows refused the schedule change. Try again as administrator.")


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
    if not WINDOWS:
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
    if not (WINDOWS and getattr(sys, "frozen", False)):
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
    if not WINDOWS:
        if when == "off":
            return "Run 'crontab -e' and delete the smartfox-den line."
        import shlex
        hour, minute = when.split(":")
        line = " ".join(shlex.quote(a) for a in self_command("run")).replace("%", "\\%")
        return ("Run 'crontab -e' and add this line:\n"
                f"{int(minute)} {int(hour)} * * * {line}")
    if when == "off":
        remove_task(TASK_NAME)
    else:
        add_task(TASK_NAME, f"-Daily -At '{when}'", "run")
    save_json(SCHEDULE, {"time": when, "exe": self_command()[0]})
    if when == "off":
        return "Daily backup turned off."
    return (f"Daily backup set for {when}. If the PC is off then, it runs the next time "
            "you are signed in.")


# ---------------------------------------------------------------- alerts

ALERTS = os.path.join(HOME_DIR, "alerts.json")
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
    if not call(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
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
             "failed": "Backup FAILED", "test": "Test alert"}[status]
    lines = ["Computer: " + platform.node(), "Time: " + dt.datetime.now().strftime("%Y-%m-%d %H:%M")]
    if reason:
        lines.append("Reason: " + reason)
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
        colour = {"failed": "Attention", "skipped": "Warning"}.get(status, "Good")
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
    return status in ("failed", "test") or bool(cfg.get("on_" + status))


def send_alerts(status, reason="", job=None, cfg=None, unattended=False):
    """Tell everyone who asked. Returns a list of problems; a broken alert never breaks a backup."""
    cfg = cfg or load_alerts()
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
    if unattended and cfg["popup"] and WINDOWS:
        popup(title, reason or (f"{job.copied:,} files copied, {job.errors:,} skipped." if job else ""))
    return problems


# ---------------------------------------------------------------- dashboard

DASHBOARD = os.path.join(HOME_DIR, "dashboard.json")
OUTBOX = os.path.join(HOME_DIR, "outbox")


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
    cfg, free = load_json(SETTINGS), None
    with contextlib.suppress(OSError, TypeError):
        free = shutil.disk_usage(cfg.get("dest")).free if cfg.get("dest") else None
    return {"sources": cfg.get("sources", []), "dest": cfg.get("dest", ""), "free": free,
            "keep_days": cfg.get("keep_days", 30), "excludes": len(cfg.get("exclude", [])),
            "schedule": load_json(SCHEDULE).get("time", ""), "admin": is_admin()}


def queue_report(status, reason, job, seconds):
    """Saved to disk first, so a backup that ended while offline is still reported later."""
    if not load_link():
        return
    import uuid
    name = str(uuid.uuid4())
    report = {"id": name, "ended": time.time(), "status": status, "reason": reason, "seconds": round(seconds)}
    if job:
        report.update(copied=job.copied, bytes=job.done_bytes, skipped=job.errors, online_only=job.online_only)
    with contextlib.suppress(OSError):
        save_json(os.path.join(OUTBOX, name + ".json"), report)


class Reporter:
    """Talks to the dashboard from its own thread: every minute, or every 10 seconds during a backup.

    can() lists the commands that make sense right now, and do(kind, args) carries one out and
    returns a short message. Anything else the server might send is ignored.
    """
    KINDS = ("run", "stop", "schedule", "keep_days")

    def __init__(self, current, can, do, on_status=lambda text: None):
        self.current, self.can, self.do, self.on_status = current, can, do, on_status
        self.results, self.wake, self.ended = [], threading.Event(), False
        self.eager = 0.0              # stay quick for a while after someone sends a command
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
                    pause = 1 if again else 10 if quick else 60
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
                try:
                    message, ok = self.do(kind, command.get("args") or {}), True
                except Exception as exc:
                    message, ok = str(exc), False
                self.results.append({"id": command.get("id"), "ok": ok, "message": message})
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
    if not WINDOWS:
        raise BackupError("The daily time can only be changed from here on Windows.")
    return schedule(when)


def remote_keep_days(args):
    """The limit is checked here too, so a hijacked dashboard cannot wipe the old versions."""
    days = args.get("days")
    if type(days) is not int or days != 0 and not 7 <= days <= 3650:
        raise BackupError("Old versions are kept for at least 7 days.")
    save_json(SETTINGS, {**load_json(SETTINGS), "keep_days": days})
    return "Kept for ever" if days == 0 else f"Kept for {days} days"


# ---------------------------------------------------------------- tray

WINDOW_LOCK = os.path.join(HOME_DIR, "window.lock")
SHOW_REQUEST = os.path.join(HOME_DIR, "show-window")
TRAY_HINT = os.path.join(HOME_DIR, "tray-hint-shown")


class OneWindow:
    """Opening the app again brings back the copy in the tray instead of starting a second."""

    def __init__(self):
        self.handle = None

    def claim(self):
        os.makedirs(HOME_DIR, exist_ok=True)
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


def icon_image(size):
    """The app icon: a fox with an "up" arrow for its blaze. Needs Pillow, which comes with pystray.

    Small sizes are the fox alone, so it stays readable in the tray and the taskbar.
    """
    from PIL import Image, ImageDraw
    n, tile = 1024, size >= 48
    image = Image.new("RGBA", (n, n))
    pen = ImageDraw.Draw(image)
    grow, cx, cy = (1.42, 512, 540) if tile else (2.0, 512, 512)
    if tile:
        pen.rounded_rectangle((24, 24, 1000, 1000), 220, fill="#101d36")
        for x, y, r in ((170, 300, 9), (512, 150, 12), (860, 330, 9), (200, 800, 12), (810, 840, 10),
                        (330, 130, 6), (720, 190, 7), (130, 560, 6), (900, 610, 7)):
            pen.ellipse((x - r, y - r, x + r, y + r), fill="#cfe0ff")

    def part(colour, *points, mirror=False):
        """Points are on a 512 grid centred on the fox."""
        for flip in ((1, -1) if mirror else (1,)):
            pen.polygon([(cx + flip * (x - 256) * grow, cy + (y - 262) * grow) for x, y in points],
                        fill=colour)

    part("#f47a2a", (78, 44), (190, 150), (322, 150), (434, 44), (452, 270), (256, 480), (60, 270))
    part("#d9591a", (256, 150), (322, 150), (434, 44), (452, 270), (256, 480))       # shaded side
    part("#3a1a14", (104, 96), (166, 156), (98, 206), mirror=True)                    # ears
    part("#fff4e8", (60, 270), (176, 318), (256, 480), mirror=True)                   # cheeks
    part("#fff4e8", (256, 172), (322, 256), (282, 256), (282, 350), (230, 350), (230, 256), (190, 256))
    part("#1a1420", (124, 244), (186, 278), (148, 288), mirror=True)                  # eyes
    part("#1a1420", (222, 436), (290, 436), (256, 482))                               # nose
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

    # A fox among the stars: ears, cheeks, chin, brow and nose.
    FOX = [(-30, -34), (-11, -15), (11, -15), (30, -34), (27, 2), (0, 31), (-27, 2), (0, 8)]
    FOX_LINES = [(0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 6), (6, 0), (6, 7), (7, 4), (7, 5)]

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

    dest = tk.StringVar(value=saved.get("dest", ""))
    exclude = tk.StringVar(value="; ".join(saved.get("exclude", [])))
    keep = tk.StringVar(value=str(saved.get("keep_days", 30)))
    verify = tk.BooleanVar(value=saved.get("verify", False))
    at = tk.StringVar(value="20:00")
    status = tk.StringVar()

    def label(row, text):
        ttk.Label(box, text=text, style="Dim.TLabel").grid(row=row, column=0, sticky="w", padx=(0, 16), pady=5)

    label(0, "Back up to")
    ttk.Entry(box, textvariable=dest).grid(row=0, column=1, sticky="ew", pady=5)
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
            dest.set(os.path.normpath(chosen))
            wanted = default_sources(chosen)
            for path, var in ticks.items():
                var.set(path in wanted)

    label(2, "Leave out")
    ttk.Entry(box, textvariable=exclude).grid(row=2, column=1, columnspan=2, sticky="ew", pady=5)
    example = "node_modules; C:\\Games; *.iso" if WINDOWS else "node_modules; /opt/games; *.iso"
    ttk.Label(box, text=f"Optional, separated by semicolons. Example: {example}",
              style="Dim.TLabel").grid(row=3, column=1, columnspan=2, sticky="w")

    label(4, "Old versions")
    row4 = ttk.Frame(box)
    row4.grid(row=4, column=1, columnspan=2, sticky="w", pady=5)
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
    stop_btn = ttk.Button(row6, text="Stop", command=cancel.set, state="disabled")
    stop_btn.pack(side="left")
    if WINDOWS and not is_admin():
        ttk.Button(row6, text="Restart as administrator", command=lambda: elevate()).pack(side="right")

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
                "verify": verify.get()}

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

    def start_backup():
        if busy[0]:
            return
        try:
            cfg = collect()
            Backup(**engine_args(cfg))          # checks the settings before saving them
            save_json(SETTINGS, cfg)
        except (BackupError, OSError) as exc:
            show_window()
            messagebox.showerror(APP, str(exc))
            return
        launch(lambda hooks: Backup(**engine_args(cfg), **hooks))

    def start_restore():
        source = dest.get().strip()
        if not source or not os.path.isdir(os.path.join(backup_root(source), "latest")):
            source = filedialog.askdirectory(title="Which backup? Choose its PC-Backup-... folder")
            if not source:
                return
        to = filedialog.askdirectory(title="Restore into which folder?")
        if to and messagebox.askokcancel(
                "Restore", f"Copy everything from the last backup into\n{os.path.normpath(to)}?\n\n"
                           "Files already there are left alone."):
            launch(lambda hooks: Restore(source, os.path.normpath(to), **hooks),
                   restoring=True)

    def set_schedule(when):
        try:
            if when != "off":
                cfg = collect()
                Backup(**engine_args(cfg))
                save_json(SETTINGS, cfg)
            write(schedule(when))
        except (BackupError, OSError) as exc:
            messagebox.showerror(APP, str(exc))

    def elevate():
        import ctypes
        if busy[0]:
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
                        launch(lambda hooks, cfg=cfg: Backup(**engine_args(cfg), **hooks), quiet=True)
                elif kind == "keep":
                    keep.set(data[0])
                elif kind == "stop":
                    cancel.set()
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
                    if kind == "end" and win.state() == "withdrawn" and load_alerts()["popup"]:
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
        if load_link() and not messagebox.askokcancel(
                APP, "The dashboard cannot manage this PC until SmartFox Den is opened again. Quit?"):
            return False
        if busy[0]:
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

    reporter = Reporter(lambda: current[0], can, do, lambda text: link_status.__setitem__(0, text))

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
               "change the daily time, and change how long old versions are kept (7 days or more).\n"
               "It cannot see file names, open files, restore, or change what is backed up or where to.")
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
        if WINDOWS:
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
    p.add_argument("--dry-run", action="store_true", help="only show what would be copied")
    p = sub.add_parser("restore", help="copy files back out of the last backup")
    p.add_argument("--dest", help="where the backup is (default: saved location)")
    p.add_argument("--to", required=True, help="folder to restore into")
    p.add_argument("--only", default="", help="restore one folder, for example C/Users/me")
    p.add_argument("--overwrite", action="store_true", help="replace files that already exist")
    p = sub.add_parser("connect", help="connect this PC to the web dashboard")
    p.add_argument("address", help="dashboard address, https://...")
    p.add_argument("code", help="code from Add computers")
    sub.add_parser("test-alert", help="send a test alert")
    p = sub.add_parser("schedule", help="back up every day")
    p.add_argument("time", help="HH:MM, or off")
    parser.add_argument("--tray", action="store_true", help="start hidden in the tray")
    args = parser.parse_args()
    if not args.command:
        return gui(args.tray)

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
            return Restore(args.dest or cfg["dest"], args.to, args.only, args.overwrite,
                           cancel=cancel).run()
        if args.dest:
            args.dest = os.path.abspath(args.dest)
            if args.dest != cfg.get("dest") and not args.source:
                cfg.pop("sources", None)       # new location: work out the drives again
        if args.source:
            args.source = [os.path.abspath(s) for s in args.source]
        for key, value in (("dest", args.dest), ("sources", args.source), ("exclude", args.exclude),
                           ("keep_days", args.keep_days), ("verify", args.verify)):
            if value is not None:
                cfg[key] = value
        if args.dry_run:
            return Backup(**engine_args(cfg), dry_run=True, cancel=cancel).run()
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
            job = Backup(**engine_args(cfg), cancel=cancel)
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
