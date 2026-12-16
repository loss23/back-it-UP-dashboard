"""
A whole backup in one encrypted, compressed file: <computer>.den

    0         header, twice: how the password unlocks the key
    64 KB     two slots. Each says where the index of one finished state is. The newest readable one counts
    1 MB      chunks of files and of indexes, in any order

Rules that keep the file good through power cuts and lost connections:
  - Whatever the two slots lead to is never overwritten. New data goes to free places or to the end.
  - A slot is only written once everything it leads to is safely on the disk.
So an interrupted backup leaves the state from its last save, and the next backup goes on from there.

Space of versions that are no longer kept is used again, so the file does not need to be rewritten.
Everything is sealed with AES-256-GCM: a changed or damaged chunk is noticed, never restored silently.
"""
import collections
import concurrent.futures
import contextlib
import errno
import hashlib
import json
import os
import sqlite3
import struct
import time
import types
import zlib

MAGIC = b"SFDEN01\n"
HEADERS, SLOTS, START = (0, 32 * 1024), (64 * 1024, 512 * 1024), 1024 * 1024
SLOT_SIZE = 64 * 1024
CHUNK, INDEX_CHUNK = 4 * 1024 * 1024, 16 * 1024 * 1024
HOLE = 64 * 1024                      # smaller gaps wait until a neighbour is free too
PART = struct.Struct("<QQI")          # chunk id, place, length
SUFFIX = ".den"


class FileProblem(Exception):
    """Something is wrong with the backup file itself, in words for people."""


class WrongPassword(FileProblem):
    pass


def aes(key):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return AESGCM(key)


# ---------------------------------------------------------------- the password

def stretch(password, how):
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(how["salt"]), n=how["n"], r=how["r"], p=how["p"],
                          maxmem=256 * how["n"] * how["r"], dklen=32)


def new_lock(password):
    """(lock, key). The lock is what goes into the file: useless without the password."""
    key, how, nonce = os.urandom(32), {"salt": os.urandom(16).hex(), "n": 2 ** 16, "r": 8, "p": 1}, os.urandom(12)
    ident = os.urandom(16).hex()
    sealed = aes(stretch(password, how)).encrypt(nonce, key, ident.encode())
    return {"v": 1, "id": ident, "kdf": how, "key": (nonce + sealed).hex()}, key


def unlock(lock, password):
    from cryptography.exceptions import InvalidTag
    try:
        raw, how = bytes.fromhex(lock["key"]), lock["kdf"]
        if not (how["n"] <= 2 ** 20 and how["r"] <= 16 and how["p"] <= 4):
            raise ValueError("unlikely numbers")
        return aes(stretch(password, how)).decrypt(raw[:12], raw[12:], lock["id"].encode())
    except InvalidTag:
        raise WrongPassword("That is not the password of this backup file.") from None
    except (KeyError, TypeError, ValueError) as exc:
        raise FileProblem(f"The backup file cannot be read: {exc}") from None


def read_lock(path):
    with open(path, "rb") as f:
        for place in HEADERS:
            f.seek(place)
            raw = f.read(8192)
            if raw[:8] == MAGIC:
                size = int.from_bytes(raw[8:12], "little")
                body, check = raw[12:12 + size], raw[12 + size:44 + size]
                if hashlib.sha256(body).digest() == check:
                    return json.loads(body)
    raise FileProblem(f"{os.path.basename(path)} is not a SmartFox Den backup file, or it is damaged.")


# ---------------------------------------------------------------- reading and writing chunks

class Box:
    """Seals and opens chunks. Safe to use from several threads."""

    def __init__(self, key):
        self.aes = aes(key)

    def seal(self, ident, block):
        small = b"\1"
        # A quick taste first, so videos, photos and archives are not compressed for nothing.
        taste = block if len(block) <= 65536 else block[len(block) // 2:][:65536]
        if len(zlib.compress(taste, 1)) < len(taste) * 0.95:
            small = b"\1" + zlib.compress(block, 5)
        if len(small) == 1 or len(small) > len(block):
            small = b"\0" + block
        nonce = os.urandom(12)
        return nonce + self.aes.encrypt(nonce, small, ident.to_bytes(8, "little"))

    def open(self, ident, raw):
        from cryptography.exceptions import InvalidTag
        try:
            small = self.aes.decrypt(raw[:12], raw[12:], ident.to_bytes(8, "little"))
        except (InvalidTag, ValueError):
            raise OSError(errno.EIO, "this part of the backup file is damaged") from None
        return zlib.decompress(small[1:]) if small[0] else small[1:]


SCHEMA = """
CREATE TABLE meta (name TEXT PRIMARY KEY, value);
CREATE TABLE runs (stamp TEXT PRIMARY KEY, done INTEGER NOT NULL);
CREATE TABLE dirs (id INTEGER PRIMARY KEY, parent INTEGER NOT NULL, key TEXT NOT NULL, name TEXT NOT NULL, added TEXT NOT NULL, gone TEXT NOT NULL DEFAULT '');
CREATE INDEX dirs_in ON dirs (parent, key);
CREATE TABLE files (id INTEGER PRIMARY KEY, dir INTEGER NOT NULL, key TEXT NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL, mtime INTEGER NOT NULL,
  added TEXT NOT NULL, gone TEXT NOT NULL DEFAULT '', parts BLOB NOT NULL);
CREATE INDEX files_in ON files (dir, key);
CREATE INDEX files_gone ON files (gone) WHERE gone != '';
CREATE TABLE free (place INTEGER PRIMARY KEY, length INTEGER NOT NULL, since INTEGER NOT NULL);
CREATE TABLE indexes (seq INTEGER NOT NULL, place INTEGER NOT NULL, length INTEGER NOT NULL);
"""
TOP = 0                               # the id of the folder that holds everything


class Den:
    """Shared by reading and writing: the slots and a working copy of the index on this PC."""

    def __init__(self, path, key, cache):
        self.path, self.key, self.cache, self.box = path, key, cache, Box(key)
        self.f = self.db = None

    def read_slot(self, which):
        self.f.seek(SLOTS[which])
        raw = self.f.read(SLOT_SIZE)
        size = int.from_bytes(raw[:4], "little")
        try:
            slot = json.loads(self.box.open(which, raw[4:4 + size]))
            return slot if 28 < size <= SLOT_SIZE - 4 else None
        except (OSError, ValueError, zlib.error):
            return None

    def newest(self):
        slots = [s for s in (self.read_slot(0), self.read_slot(1)) if s]
        return sorted(slots, key=lambda s: -s["seq"])

    def note(self):
        return self.cache + ".json"

    def close_db(self):
        if self.db:
            self.db.close()
            self.db = None

    def load(self):
        """Open the working copy of the index, fetched from the file unless it is still right."""
        slots = self.newest()
        if not slots:
            raise FileProblem("The list of files inside the backup file cannot be read.")
        problem = None
        for slot in slots:
            try:
                self.fetch(slot)
                return slot
            except (OSError, zlib.error, sqlite3.DatabaseError) as exc:
                problem = exc
        raise FileProblem(f"The list of files inside the backup file is damaged: {problem}")

    def fetch(self, slot):
        wanted = {"id": self.lock["id"], "seq": slot["seq"], "made": slot["made"]}
        self.close_db()
        with contextlib.suppress(OSError, ValueError):
            with open(self.note(), encoding="utf-8") as f:
                if json.load(f) == wanted:
                    self.db = self.connect()
                    self.db.execute("SELECT COUNT(*) FROM runs").fetchone()
                    return
        self.close_db()
        os.makedirs(os.path.dirname(self.cache), exist_ok=True)
        for old in (self.note(), self.cache, self.cache + "-journal"):
            with contextlib.suppress(FileNotFoundError):
                os.remove(old)
        check = hashlib.sha256()
        with open(self.cache, "wb") as out:
            for ident, place, length in slot["index"]:
                block = self.part(ident, place, length)
                check.update(block)
                out.write(block)
        if check.hexdigest() != slot["sha256"]:
            raise OSError(errno.EIO, "its checksum is wrong")
        self.db = self.connect()
        # The file cannot say inside this list where the list itself is, so that comes from the slot.
        self.db.execute("DELETE FROM indexes WHERE seq = ?", (slot["seq"],))
        self.db.executemany("INSERT INTO indexes VALUES (?, ?, ?)", [(slot["seq"], *room) for room in slot["rooms"]])
        self.db.commit()
        self.remember(wanted)

    def remember(self, wanted):
        with open(self.note(), "w", encoding="utf-8") as f:
            json.dump(wanted, f)

    def connect(self):
        db = sqlite3.connect(self.cache, check_same_thread=False, isolation_level="DEFERRED")
        db.execute("PRAGMA journal_mode=MEMORY")
        db.execute("PRAGMA synchronous=OFF")   # a copy that was cut short is fetched again
        db.execute("PRAGMA cache_size=-65536")
        return db

    def part(self, ident, place, length):
        self.f.seek(place)
        raw = self.f.read(length)
        if len(raw) != length:
            raise OSError(errno.EIO, "this part of the backup file is missing")
        return self.box.open(ident, raw)

    def meta(self, name, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE name = ?", (name,)).fetchone()
        return row[0] if row else default

    def points(self, limit=60):
        """Finished backups that can be put back exactly, newest first."""
        return [r[0] for r in self.db.execute("SELECT stamp FROM runs WHERE done = 1 AND stamp >= ? ORDER BY stamp DESC LIMIT ?",
                                              (self.meta("pruned", ""), limit))]

    def close(self):
        self.close_db()
        if self.f:
            self.f.close()
            self.f = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class Entry:
    """One version of a file in the backup."""

    def __init__(self, name, parts, ident):
        self.name, self.parts, self.ident = name, parts, ident

    def __str__(self):
        return self.name

    def startswith(self, text):       # it never lies in a snapshot
        return False


class Reading:
    """Looks like an open file. Every read() gives one chunk."""

    def __init__(self, den, parts):
        self.den, self.parts = den, PART.iter_unpack(parts)

    def read(self, _=None):
        part = next(self.parts, None)
        return self.den.part(*part) if part else b""

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


class Reader(Den):
    def __init__(self, path, key, cache, when=""):
        super().__init__(path, key, cache)
        self.lock, self.when = read_lock(path), when
        self.f = open(path, "rb")
        try:
            self.load()
        except BaseException:
            self.close()
            raise
        self.then = ("gone = ''", ()) if not when else ("added <= ? AND (gone = '' OR gone > ?)", (when, when))

    def child(self, parent, key):
        return self.db.execute(f"SELECT id, name FROM dirs WHERE parent = ? AND key = ? AND {self.then[0]}",
                               (parent, key, *self.then[1])).fetchone()

    def folder(self, parent):
        """(folders [(name, id)], files [(name, Entry, stat)])"""
        rule, values = self.then
        folders = self.db.execute(f"SELECT name, id FROM dirs WHERE parent = ? AND {rule}", (parent, *values)).fetchall()
        files = [(name, Entry(name, parts, ident), self.info(size, mtime)) for ident, name, size, mtime, parts in
                 self.db.execute(f"SELECT id, name, size, mtime, parts FROM files WHERE dir = ? AND {rule}", (parent, *values))]
        return folders, files

    def file(self, parent, key):
        row = self.db.execute(f"SELECT id, name, size, mtime, parts FROM files WHERE dir = ? AND key = ? AND {self.then[0]}",
                              (parent, key, *self.then[1])).fetchone()
        return row and (Entry(row[1], row[4], row[0]), self.info(row[2], row[3]))

    @staticmethod
    def info(size, mtime):
        return types.SimpleNamespace(st_size=size, st_mtime=mtime / 1e9, st_mtime_ns=mtime, st_atime_ns=mtime, st_mode=0o100644)

    def open(self, entry, _=None):
        return Reading(self, entry.parts)


class Adding:
    """A file on its way into the backup."""
    __slots__ = ("row", "parts", "waiting", "read", "failed", "then")

    def __init__(self, row, then):
        self.row, self.parts, self.waiting, self.read, self.failed, self.then = row, [], 0, False, False, then


class Writer(Den):
    def __init__(self, path, lock, key, cache, stamp, verify=False, spare=0):
        super().__init__(path, key, cache)
        self.stamp, self.verify, self.spare = stamp, verify, spare
        self.queue, self.pool = collections.deque(), None
        self.written = 0              # bytes put into the file by this backup
        self.room_checked = 0
        fresh = not os.path.exists(path)
        self.lock = lock
        if fresh:
            self.create()
        elif read_lock(path)["id"] != lock["id"]:
            raise WrongPassword("The backup file there was made with another password.")
        self.f = open(path, "r+b", buffering=1024 * 1024)
        try:
            self.slot = self.load()
            self.forget()
            self.begin()
            last = self.db.execute("SELECT MAX(stamp) FROM runs").fetchone()[0] or ""
            if self.stamp <= last:    # the clock went back, for example at the end of summer time
                self.stamp = later(last)
            self.db.execute("INSERT INTO runs VALUES (?, 0)", (self.stamp,))
        except BaseException:
            self.close()
            raise
        self.pool = concurrent.futures.ThreadPoolExecutor(min(8, max(2, (os.cpu_count() or 2) - 1)))

    def create(self):
        """Made under another name first, so a half-made file is never mistaken for a backup."""
        body = json.dumps(self.lock).encode()
        head = MAGIC + len(body).to_bytes(4, "little") + body + hashlib.sha256(body).digest()
        temp = self.path + ".new"
        os.makedirs(os.path.dirname(self.cache), exist_ok=True)
        for old in (self.note(), self.cache, self.cache + "-journal"):
            with contextlib.suppress(FileNotFoundError):
                os.remove(old)
        db = self.connect()
        db.executescript(SCHEMA)
        db.execute("INSERT INTO meta VALUES ('next', 16), ('pruned', '')")
        db.commit()
        db.close()
        with open(temp, "w+b") as self.f:
            for place in HEADERS:
                self.f.seek(place)
                self.f.write(head)
            self.f.seek(START - 1)
            self.f.write(b"\0")
            with open(self.cache, "rb") as f:
                raw = f.read()
            sealed = self.box.seal(8, raw)
            self.f.write(sealed)
            self.f.flush()
            os.fsync(self.f.fileno())
            self.write_slot({"seq": 1, "made": os.urandom(8).hex(), "end": START + len(sealed), "index": [[8, START, len(sealed)]],
                             "rooms": [[START, len(sealed)]], "sha256": hashlib.sha256(raw).hexdigest()})
        os.replace(temp, self.path)

    def write_slot(self, slot):
        which = slot["seq"] % 2
        raw = self.box.seal(which, json.dumps(slot).encode())
        if len(raw) > SLOT_SIZE - 4:
            raise FileProblem("The list of files is too long for this kind of backup.")
        self.f.seek(SLOTS[which])
        self.f.write(len(raw).to_bytes(4, "little") + raw)
        self.f.flush()
        os.fsync(self.f.fileno())
        if self.read_slot(which) != slot:
            raise FileProblem("The backup file could not be saved properly. The drive may be failing.")

    def forget(self):
        """From here on the working copy is ahead of the file. If we stop now, it is fetched again."""
        with contextlib.suppress(FileNotFoundError):
            os.remove(self.note())

    # -- places

    def begin(self):
        """Gather the places that neither of the two saved states uses."""
        saved, self.end = self.slot["seq"], self.slot["end"]
        self.tag = saved + 1
        rows = self.db.execute("SELECT place, length FROM free WHERE since < ? ORDER BY place", (saved,)).fetchall()
        self.db.execute("DELETE FROM free WHERE since < ?", (saved,))
        holes = []
        for place, length in rows:
            if holes and holes[-1][0] + holes[-1][1] == place:
                holes[-1][1] += length
            else:
                holes.append([place, length])
        if holes and sum(holes[-1]) == self.end:
            self.end = holes.pop()[0]
        self.crumbs = [h for h in holes if h[1] < HOLE]
        self.holes = collections.deque(h for h in holes if h[1] >= HOLE)
        self.reusable = sum(h[1] for h in self.holes)

    def place(self, length):
        while self.holes:
            hole = self.holes[0]
            if hole[1] >= length:
                at, hole[0], hole[1] = hole[0], hole[0] + length, hole[1] - length
                return at
            self.crumbs.append(self.holes.popleft())
        self.end += length
        return self.end - length

    def put(self, sealed):
        at = self.place(len(sealed))
        try:
            if self.spare and self.written - self.room_checked > 256 * 1024 * 1024:
                self.room_checked = self.written
                import shutil
                if shutil.disk_usage(os.path.dirname(self.path)).free < self.spare:
                    raise OSError(errno.ENOSPC, "full")
            self.f.seek(at)
            self.f.write(sealed)
            if self.verify:
                self.f.flush()
                self.f.seek(at)
                if self.f.read(len(sealed)) != sealed:
                    raise FileProblem("What was written to the backup file reads back differently. The drive may be failing.")
        except OSError as exc:
            raise self.trouble(exc) from None
        self.written += len(sealed)
        return at

    def trouble(self, exc):
        if exc.errno == errno.ENOSPC:
            return FileProblem("The destination is full.")
        if exc.errno == errno.EFBIG or exc.errno == errno.EINVAL and self.end > 0xFFFF0000:
            return FileProblem("This drive cannot hold files over 4 GB (it is formatted as FAT32). Format it as NTFS or exFAT, "
                               "or use another drive.")
        return FileProblem(f"The connection to the backup file was lost: {exc.strerror or exc}")

    def release(self, parts, since=None):
        self.db.executemany("INSERT OR REPLACE INTO free VALUES (?, ?, ?)",
                            [(place, length, self.tag if since is None else since) for _, place, length in parts])

    def next_id(self):
        self.ids = getattr(self, "ids", None) or self.meta("next")
        self.ids += 1
        return self.ids - 1

    # -- what is in the backup now

    def current(self, folder):
        """{key: (name, is folder, size, mtime in seconds, id)}"""
        found = {key: (name, True, 0, 0, ident) for key, name, ident in
                 self.db.execute("SELECT key, name, id FROM dirs WHERE parent = ? AND gone = ''", (folder,))}
        found.update((key, (name, False, size, mtime / 1e9, ident)) for key, name, size, mtime, ident in
                     self.db.execute("SELECT key, name, size, mtime, id FROM files WHERE dir = ? AND gone = ''", (folder,)))
        return found

    def make_folder(self, parent, name):
        key = os.path.normcase(name)
        row = self.db.execute("SELECT id FROM dirs WHERE parent = ? AND key = ? AND gone = ''", (parent, key)).fetchone()
        return row[0] if row else self.db.execute("INSERT INTO dirs (parent, key, name, added) VALUES (?, ?, ?, ?)",
                                                  (parent, key, name, self.stamp)).lastrowid

    def remove(self, item):
        """Not in the newest state any more. It stays in the earlier ones."""
        _, is_folder, _, _, ident = item
        if not is_folder:
            self.db.execute("UPDATE files SET gone = ? WHERE id = ?", (self.stamp, ident))
            return 1
        count, stack = 0, [ident]
        while stack:
            folder = stack.pop()
            count += self.db.execute("UPDATE files SET gone = ? WHERE dir = ? AND gone = ''", (self.stamp, folder)).rowcount
            stack.extend(r[0] for r in self.db.execute("SELECT id FROM dirs WHERE parent = ? AND gone = ''", (folder,)))
            self.db.execute("UPDATE dirs SET gone = ? WHERE id = ?", (self.stamp, folder))
        return count

    def add(self, folder, name, info, blocks, old=None, then=lambda: None):
        """Put a file in. blocks gives its content. If reading it fails, the older version stays.

        Compressing and sealing run beside the reading, so this returns before everything is written.
        """
        item = Adding((folder, os.path.normcase(name), name, info.st_mtime_ns, old), then)
        size = 0
        try:
            for block in blocks:
                size += len(block)
                ident = self.next_id()
                item.waiting += 1
                self.queue.append((item, ident, self.pool.submit(self.box.seal, ident, block)))
                self.drain(16 if len(self.queue) > 24 else None)
        except BaseException:
            item.failed = item.read = True
            self.settle(item)
            raise
        item.row += (size,)
        item.read = True
        self.settle(item)
        if len(self.queue) > 24:
            self.drain(16)

    def drain(self, keep=None):
        """Write finished chunks, in order. keep: wait until no more than this many are left."""
        while self.queue and (self.queue[0][2].done() or keep is not None and len(self.queue) > keep):
            item, ident, work = self.queue.popleft()
            sealed = work.result()
            if not item.failed:
                item.parts.append((ident, self.put(sealed), len(sealed)))
            item.waiting -= 1
            self.settle(item)

    def settle(self, item):
        if not item.read or item.waiting:
            return
        if item.failed:
            self.release(item.parts, 0)
            return
        folder, key, name, mtime, old, size = item.row
        if old:
            self.remove(old)
        self.db.execute("INSERT INTO files (dir, key, name, size, mtime, added, parts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (folder, key, name, size, mtime, self.stamp, b"".join(PART.pack(*p) for p in item.parts)))
        item.then()

    def copy_again(self, idents):
        """These turned out to be damaged. With another date, the next backup takes them again."""
        self.db.executemany("UPDATE files SET mtime = ? WHERE id = ?", [(86400 * 10 ** 9, i) for i in idents])

    def prune(self, before):
        """Forget versions that were replaced or deleted before this time, and free their space."""
        rows = self.db.execute("SELECT id, parts, gone FROM files WHERE gone != '' AND gone < ?", (before,))
        count, newest = 0, ""
        while True:
            some = rows.fetchmany(2000)
            if not some:
                break
            for _, parts, gone in some:
                self.release(PART.iter_unpack(parts))
                newest = max(newest, gone)
            count += len(some)
        newest = max(newest, self.db.execute("SELECT MAX(gone) FROM dirs WHERE gone != '' AND gone < ?", (before,)).fetchone()[0] or "")
        if newest:
            self.db.execute("DELETE FROM files WHERE gone != '' AND gone < ?", (before,))
            self.db.execute("DELETE FROM dirs WHERE gone != '' AND gone < ?", (before,))
            self.db.execute("UPDATE meta SET value = MAX(value, ?) WHERE name = 'pruned'", (newest,))
        self.db.execute("DELETE FROM runs WHERE stamp < ? AND stamp < (SELECT value FROM meta WHERE name = 'pruned')", (before,))
        return count

    # -- saving

    def save(self, done=False):
        """Make everything so far permanent. done: this backup is complete."""
        self.drain(0)
        seq = self.slot["seq"] + 1
        if done:
            self.db.execute("UPDATE runs SET done = 1 WHERE stamp = ?", (self.stamp,))
        # The list of two states ago is not needed any more.
        for _, place, length in self.db.execute("SELECT seq, place, length FROM indexes WHERE seq < ?", (seq - 1,)).fetchall():
            self.release([(0, place, length)])
        self.db.execute("DELETE FROM indexes WHERE seq < ?", (seq - 1,))
        self.db.execute("UPDATE meta SET value = ? WHERE name = 'next'", (self.next_id() + 4096,))
        self.ids = None
        self.db.commit()
        if self.db.execute("PRAGMA freelist_count").fetchone()[0] * 3 > self.db.execute("PRAGMA page_count").fetchone()[0]:
            self.db.execute("VACUUM")
        # Keep a place for the list before writing it, because the list says which places are free.
        guess = sum(p[2] for p in self.slot["index"]) * 5 // 4 + 1024 * 1024
        room = next((h for h in self.holes if h[1] >= guess), None)
        if room:
            start, room[0], room[1] = room[0], room[0] + guess, room[1] - guess
        self.db.executemany("INSERT OR REPLACE INTO free VALUES (?, ?, 0)", [h for h in [*self.holes, *self.crumbs] if h[1]])
        self.db.commit()
        rooms, at, index, check = [[start, guess]] if room else [], start if room else self.end, [], hashlib.sha256()
        left, base, number = guess if room else 0, self.end, self.meta("next") - 4096
        with open(self.cache, "rb") as f:
            pending = collections.deque()
            while True:
                block = f.read(INDEX_CHUNK)
                if block:
                    check.update(block)
                    pending.append((number, self.pool.submit(self.box.seal, number, block)))
                    number += 1
                if pending and (not block or len(pending) > 3):
                    ident, work = pending.popleft()
                    sealed = work.result()
                    if left >= len(sealed):
                        here, at, left = at, at + len(sealed), left - len(sealed)
                    else:
                        left, here = 0, self.end
                        self.end += len(sealed)
                    try:
                        self.f.seek(here)
                        self.f.write(sealed)
                    except OSError as exc:
                        raise self.trouble(exc) from None
                    index.append([ident, here, len(sealed)])
                elif not block:
                    break
        if self.end > base:
            rooms.append([base, self.end - base])
        slot = {"seq": seq, "made": os.urandom(8).hex(), "end": self.end, "index": index, "rooms": rooms, "sha256": check.hexdigest()}
        try:
            self.f.flush()
            os.fsync(self.f.fileno())
            self.write_slot(slot)
            if os.fstat(self.f.fileno()).st_size > self.end:
                self.f.truncate(self.end)
        except OSError as exc:
            raise self.trouble(exc) from None
        self.slot = slot
        self.db.executemany("INSERT INTO indexes VALUES (?, ?, ?)", [(seq, *r) for r in rooms])
        if done:
            self.db.commit()
            self.remember({"id": self.lock["id"], "seq": seq, "made": slot["made"]})
        else:
            self.begin()

    def close(self):
        if self.pool:
            for _, _, work in self.queue:
                work.cancel()
            self.queue.clear()
            self.pool.shutdown()
            self.pool = None
        if self.f:
            with contextlib.suppress(OSError):     # what was not saved does not matter
                self.f.close()
            self.f = None
        super().close()


def later(stamp, form="%Y-%m-%d_%H%M%S"):
    import datetime as dt
    return (dt.datetime.strptime(stamp, form) + dt.timedelta(seconds=1)).strftime(form)
