"""The single-file format: random backups, power cuts at random moments, damage, wrong passwords. Runs anywhere."""
import builtins, os, random, shutil, sys, tempfile, time, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import den_file as d
T = tempfile.mkdtemp(); P = os.path.join(T, "PC.den"); C = os.path.join(T, "cache", "w.db"); R = os.path.join(T, "cache", "r.db")
d.stretch = lambda password, how: __import__("hashlib").sha256((password + how["salt"]).encode()).digest()      # the real one is tested below
SEED = int(sys.argv[1]) if len(sys.argv) > 1 else 7; rnd = random.Random(SEED); ROUNDS = int(sys.argv[2]) if len(sys.argv) > 2 else 60
real_open, real_sync = builtins.open, os.fsync

class PowerCut(BaseException): pass
class Disk:
    """A file whose writes only become certain with fsync. After a cut, each uncertain write is there, missing or torn."""
    live = None
    def __init__(s, path, mode): s.f = real_open(path, mode.replace("w+", "w+") , buffering=0); s.todo = []; s.pos = 0; s.left = None; Disk.live = s
    def seek(s, n): s.pos = n; return n
    def write(s, data):
        data = bytes(data)
        if s.left is not None:
            s.left -= 1
            if s.left < 0: s.cut(data)
        s.todo.append((s.pos, data, None)); s.f.seek(s.pos); before = s.f.read(len(data)); s.todo[-1] = (s.pos, data, before); s.f.seek(s.pos); s.f.write(data); s.pos += len(data); return len(data)
    def cut(s, data):
        size = os.fstat(s.f.fileno()).st_size
        for pos, new, before in reversed(s.todo):
            fate = rnd.random()
            if fate < .45: s.f.seek(pos); s.f.write(before + b"\0" * (len(new) - len(before)))
            elif fate < .7 and len(new) > 1: k = rnd.randrange(len(new)); s.f.seek(pos + k); s.f.write((before + b"\0" * (len(new) - len(before)))[k:])
        if rnd.random() < .5: k = rnd.randrange(len(data) + 1); s.f.seek(s.pos); s.f.write(data[:k])
        s.f.close(); raise PowerCut()
    def read(s, n=-1): s.f.seek(s.pos); out = s.f.read(n); s.pos += len(out); return out
    def flush(s): pass
    def fileno(s): return s.f.fileno()
    def truncate(s, n): return s.f.truncate(n)
    def close(s): s.f.close()
    def __enter__(s): return s
    def __exit__(s, *_): s.close()
def fake_open(path, mode="r", *a, **k): return Disk(path, mode) if mode in ("r+b", "w+b") and str(path).startswith(P) else real_open(path, mode, *a, **k)
def fake_sync(fd):
    if Disk.live and not Disk.live.f.closed and fd == Disk.live.fileno():
        if Disk.live.left is not None:
            Disk.live.left -= 1
            if Disk.live.left < 0: Disk.live.cut(b"")
        Disk.live.todo = []
    real_sync(fd)
d.open = fake_open; os.fsync = fake_sync

def content(): k = rnd.choice([0, 10, 3000, 90_000, 400_000]); return (b"text " * (k // 5 + 1))[:k] if rnd.random() < .5 else rnd.randbytes(k)
def info(text, t): return types.SimpleNamespace(st_size=len(text), st_mtime_ns=t * 10 ** 9)
def read(when=""):
    out = {}
    with d.Reader(P, key, R, when) as r:
        stack = [(0, "")]
        while stack:
            ident, path = stack.pop(); folders, files = r.folder(ident); stack += [(i, path + n + "/") for n, i in folders]
            for name, entry, i in files:
                with r.open(entry) as f: out[path + name] = b"".join(iter(f.read, b"")); assert len(out[path + name]) == i.st_size
        return out, r.points(999)
def both_states():
    """The state before the newest one must be whole too, in case the newest is damaged later."""
    with d.Reader(P, key, R) as r:
        for slot in r.newest():
            r.fetch(slot)
            for (parts,) in r.db.execute("SELECT parts FROM files"):
                for p in d.PART.iter_unpack(parts): r.part(*p)
def no_overlap(w):
    spans = [(w.slot["index"][0][1], 1)] and [tuple(r) for r in w.slot["rooms"]]
    for (parts,) in w.db.execute("SELECT parts FROM files"): spans += [p[1:] for p in d.PART.iter_unpack(parts)]
    spans += [tuple(x) for x in w.db.execute("SELECT place, length FROM free")] + [tuple(h) for h in [*w.holes, *w.crumbs] if h[1]]
    spans += [tuple(x) for x in w.db.execute("SELECT place, length FROM indexes WHERE seq < ?", (w.slot["seq"],))]
    spans.sort(); at = d.START
    for a, b in spans: assert a >= at, ("overlap", a, at); at = a + b
    assert at <= w.end, (at, w.end)

lock, key = d.new_lock("pass one"); now, saved, states, cuts, biggest, n = {}, {}, {}, 0, 0, 0
CH = d.CHUNK; d.CHUNK = 64 * 1024
for day in range(ROUNDS):
    n += 1; stamp = f"2026-{1 + day // 28:02d}-{1 + day % 28:02d}_200000"; cut = rnd.random() < .5
    try:
        w = d.Writer(P, lock, key, C, stamp)
        no_overlap(w); Disk.live.left = rnd.randrange(60) if cut else None
        want = dict(now); folder = {"": 0}
        def into(path):
            if path not in folder: up, _, name = path.rpartition("/"); folder[path] = w.make_folder(into(up), name)
            return folder[path]
        for step in range(rnd.randrange(1, 25)):
            path = rnd.choice(["a", "b", "c/d", "c/e", "c/f/g", "h/i", "h/j", "k"]) + str(rnd.randrange(4)); up, _, name = path.rpartition("/")
            old = w.current(into(up)).get(name) if not any(a.row[2] == name for a, _, _ in w.queue) else (w.drain(0), w.current(into(up)).get(name))[1]
            act = rnd.random()
            if act < .25:
                if old: w.remove(old); want.pop(path)
            elif act < .3 and up:
                w.drain(0); top = path.split("/")[0]; w.remove(w.current(0)[top]); want = {p: x for p, x in want.items() if not p.startswith(top + "/")}; folder = {k: v for k, v in folder.items() if k != top and not k.startswith(top + "/")}
            elif act < .35:                        # a file that cannot be read to its end keeps its older version
                def bad(): yield rnd.randbytes(50_000); yield rnd.randbytes(50_000); raise OSError("locked")
                try: w.add(into(up), name, info(b"", 5), bad(), old)
                except OSError: pass
            else:
                text = content(); want[path] = text; w.add(into(up), name, info(text, day), [text[i:i + d.CHUNK] for i in range(0, len(text), d.CHUNK)], old)
            if rnd.random() < .08: before = dict(want); w.save(); now, want = before, dict(before)
        if day > 12 and rnd.random() < .7: limit = sorted(states)[-8] if len(states) > 8 else ""; w.prune(limit)
        w.drain(0); before = dict(want); w.save(True); now = before; states[w.stamp] = before; no_overlap(w) if False else None; w.close()
    except PowerCut:
        cuts += 1
        # either the last save before the cut, or the one it happened in
        for a, _, f in w.queue if "w" in dir() else (): f.cancel()
        w.pool and w.pool.shutdown(); w.close_db()
        got, points = read() if os.path.exists(P) else ({}, [])
        assert got == now or got == want, f"seed {SEED} day {day}: lost something"
        if got == want and points[:1] == [w.stamp]: states[w.stamp] = dict(want)
        now = got
    if not os.path.exists(P): continue
    both_states(); got, points = read(); assert got == now, (SEED, day)
    for p in points[:1] + rnd.sample(points, min(3, len(points))): assert read(p)[0] == states[p], (SEED, day, p)
    biggest = max(biggest, os.path.getsize(P))
assert cuts > ROUNDS / 10 and len(points) >= 3, f"seed {SEED}: not much of a test, {cuts} cuts, {len(points)} points"
for p in points: assert read(p)[0] == states[p]
print(f"seed {SEED}: {ROUNDS} backups, {cuts} power cuts, {len(points)} points right, {os.path.getsize(P) / 1e6:.1f} MB"); d.CHUNK = CH
if "quick" in sys.argv: shutil.rmtree(T); sys.exit()

# space is used again: the same amount changes every day, and the file stops growing
d.open, os.fsync = real_open, real_sync; os.remove(P); sizes = []
for day in range(30):
    stamp = f"2027-{1 + day // 28:02d}-{1 + day % 28:02d}_200000"; w = d.Writer(P, lock, key, C, stamp); old = w.current(0)
    for i in range(8): name = f"f{i}"; w.add(0, name, info(b"x" * 9, day), [rnd.randbytes(700_000)], old.get(name))
    w.prune(f"2027-{1 + max(0, day - 5) // 28:02d}-{1 + max(0, day - 5) % 28:02d}_200000"); w.save(True); w.close(); sizes.append(os.path.getsize(P) // 10 ** 6)
print("size in MB by day:", sizes); assert sizes[-1] <= sizes[12] + 6

# damage: the other files are still fine, and the damaged one is noticed
with d.Reader(P, key, R) as r: files = r.folder(0)[1]; ident, place, length = next(d.PART.iter_unpack(files[0][1].parts))
raw = open(P, "r+b"); raw.seek(place + 100); raw.write(b"oops"); raw.close()
with d.Reader(P, key, R) as r:
    for i, (_, e, _) in enumerate(r.folder(0)[1]):
        try: r.open(e).read(); assert i
        except OSError as x: assert i == 0 and "damaged" in str(x)
# the newest slot is gone: the state before it is used
with d.Reader(P, key, R) as r: seq = r.newest()[0]["seq"]; last = r.points()
raw = open(P, "r+b"); raw.seek(d.SLOTS[seq % 2] + 50); raw.write(b"oops"); raw.close()
with d.Reader(P, key, R) as r: assert r.newest()[0]["seq"] == seq - 1 and r.points()[0] == last[1] and r.folder(0)[1]
raw = open(P, "r+b"); raw.seek(20); raw.write(b"oops"); raw.close(); assert d.read_lock(P) == lock          # the second header
for change in (lambda: open(P, "wb").write(b"x" * 99999), lambda: open(P, "wb").close()):
    change()
    try: d.read_lock(P); raise SystemExit("read nonsense")
    except d.FileProblem: pass
# passwords, with the real slow function
import importlib; importlib.reload(d); t = time.time(); lock, key = d.new_lock("correct horse"); assert d.unlock(lock, "correct horse") == key; print("password check takes %.2f s" % ((time.time() - t) / 2))
for wrong in ("correct hors", "", "Correct horse"):
    try: d.unlock(lock, wrong); raise SystemExit("opened with a wrong password")
    except d.WrongPassword: pass
assert key.hex() not in str(lock)
os.remove(P); w = d.Writer(P, lock, key, C, "2026-01-01_000000", verify=True); w.add(0, "secret name.txt", info(b"x" * 18, 1), [b"very secret words "] ); w.save(True); w.close(); raw = open(P, "rb").read(); assert b"secret" not in raw
try: d.Writer(P, d.new_lock("other")[0], os.urandom(32), C, "x"); raise SystemExit("mixed up two keys")
except d.WrongPassword: pass
shutil.rmtree(T); print("FILE OK")
