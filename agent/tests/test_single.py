"""Backups in one file, through the whole app: exact earlier states, interruptions, another PC, repairs. Runs anywhere."""
import datetime as dt, json, os, random, re, shutil, signal, subprocess, sys, tempfile, threading, time
if len(sys.argv) > 1:                  # a backup that gets killed
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); import smartfox_den as p
    p.ALWAYS_SKIP = []; p.Snapshots.possible = staticmethod(lambda: False); p.FileBackup.SAVE_EVERY = .3; add = p.den_file.Writer.add
    def slow(*a, **k): time.sleep(.002); return add(*a, **k)
    p.den_file.Writer.add = slow; p.backup_job(p.load_json(p.SETTINGS), log=lambda t: print(t, flush=True)).run(); sys.exit()
T = tempfile.mkdtemp(); os.environ["HOME"] = os.environ["USERPROFILE"] = T; os.environ["DEN_TEST_DATA"] = os.path.join(T, "data")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import smartfox_den as p
d = p.den_file; p.ALWAYS_SKIP = []; p.Snapshots.possible = staticmethod(lambda: False); p.NOT_PERSONAL = re.compile("^$"); p.SPARE_BYTES = 0
S, D = os.path.join(T, "src"), os.path.join(T, "nas"); os.mkdir(S); os.mkdir(D); PW = "long enough password"; asked = []
def ask(q): asked.append(q); return PW
def put(path, text): path = os.path.join(S, *path.split("/")); os.makedirs(os.path.dirname(path), exist_ok=True); open(path, "w", encoding="utf-8").write(text)
def tree(top): return {os.path.relpath(os.path.join(a, f), top).replace(os.sep, "/"): open(os.path.join(a, f), encoding="utf-8").read() for a, _, fs in os.walk(top) for f in fs}
cfg = {"dest": D, "sources": [S], "keep_days": 0, "single": True}; PATH = p.den_path(D); clock = [dt.datetime(2026, 5, 1, 20)]; lines = []
def refused(work, *a, **k):
    try: work(*a, **k)
    except p.BackupError as e: return str(e)
    raise SystemExit(f"allowed: {a} {k}")
def backup(**k):
    clock[0] += dt.timedelta(hours=1); j = p.backup_job({**cfg, **k}, log=lines.append); j.stamp = clock[0].strftime(p.STAMP); code = j.run(); assert code == 0, lines[-5:]; return j
def restore(only=None, **k):
    to = tempfile.mkdtemp(dir=T); j = p.Restore(PATH, to, rel if only is None else only, flat=True, log=lambda t: None, **k); assert j.run() == 0; return to
rel = p.mirror_name(S).replace(os.sep, "/"); base = os.path.basename(S)
print(refused(p.backup_job, cfg)); assert "12 characters" in refused(p.lock_for, PATH, lambda q: "short"); p.lock_for(PATH, ask); p.lock_for(PATH, ask); assert asked == [None] and p.load_lock()[1]

random.seed(5); states, names, n = {}, ["a", "b", "ü n", "a/x", "a/y/z", "b/c", "b/c/d", "deep/er/est"], 0
for day in range(40):
    for _ in range(random.randrange(5)):
        path = os.path.join(S, *random.choice(names).split("/")); n += 1
        try:
            if random.random() < .35: shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
            else:
                if os.path.isdir(path): shutil.rmtree(path)
                os.makedirs(os.path.dirname(path), exist_ok=True); open(path, "w").write(f"version {n} " + "x" * n)
        except OSError: pass
    put("always.txt", "here"); j = backup(); states[j.stamp] = tree(S)
for stamp, want in states.items(): to = restore(when=stamp); assert tree(os.path.join(to, base)) == want, stamp; shutil.rmtree(to)        # exact, with nothing newer
assert os.listdir(D) == [os.path.basename(PATH)] and not [x for x in os.listdir(p.FILE_NOTES) if x.startswith("read-")]
assert backup().copied == 0; print(len(states), "earlier backups exact;", lines[-1])
v = p.open_view(PATH); assert v.times()[0] == clock[0].strftime(p.STAMP); v.close()

# one file, as it was, and looking inside
put("one.txt", "first"); a = backup().stamp; put("one.txt", "second one"); backup(); assert tree(restore(rel + "/one.txt", when=a)) == {"one.txt": "first"} and tree(restore(rel + "/one.txt")) == {"one.txt": "second one"}
seen = p.look_inside(PATH, {"path": rel}); items = {i[0]: i for i in seen["items"]}; assert items["one.txt"][1] == 10 and seen["path"] == rel and seen["points"][0] > a; assert len(p.look_inside(PATH, {})["items"]) == 1
for bad in ("..", "../x", "/etc", rel + "/nope", rel + "/one.txt/x"): refused(p.Restore, PATH, T, bad); refused(p.look_inside, PATH, {"path": bad})
refused(p.Restore, PATH, T, rel, when="2001-01-01_000000")

# keeping old versions for some days
real = p.dt.datetime
class Then(real):
    @classmethod
    def now(cls, tz=None): return real(2026, 5, 2, 20) + dt.timedelta(days=3)
p.dt.datetime = Then; j = p.backup_job({**cfg, "keep_days": 3}, log=lines.append); j.stamp = "2026-05-05_200000"; j.run(); p.dt.datetime = real; clock[0] = dt.datetime(2026, 5, 6)
v = p.open_view(PATH); left = v.times(); v.close(); assert 0 < len(left) < len(states); kept = [s for s in left if s in states]; refused(p.Restore, PATH, T, rel, when=sorted(states)[0])
for s in kept: assert tree(os.path.join(restore(when=s), base)) == states[s]
print(len(left), "kept after cleaning up")

# another PC has no key: the password opens it, a wrong one does not
os.rename(p.FILE_LOCK, p.FILE_LOCK + "x"); assert "password" in refused(p.Restore, PATH, T, rel); assert "not the password" in refused(p.Restore, PATH, T, rel, password="wrong password!")
assert tree(os.path.join(restore(password=PW), base)) == tree(S)
refused(p.lock_for, PATH, lambda q: "wrong password!"); assert not os.path.exists(p.FILE_LOCK); p.lock_for(PATH, ask); assert "already there" in asked[-1]; assert backup().copied == 0        # and it can go on with it
env = {**os.environ, "DEN_TEST_DATA": os.path.join(T, "other"), "DEN_PASSWORD": PW}; r = subprocess.run([sys.executable, p.__file__, "restore", "--dest", PATH, "--to", os.path.join(T, "o"), "--only", rel], env=env, capture_output=True, text=True); assert r.returncode == 0, r.stdout + r.stderr; assert tree(os.path.join(T, "o", *rel.split("/"))) == tree(S)

# stopped, and killed, in the middle
for i in range(1500): put(f"many/{i % 40}/{i}.txt", f"text {i} " * 50)
stop = threading.Event(); j = p.backup_job(cfg, log=lines.append, cancel=stop); add = d.Writer.add
def count(self, *x, **k):
    add(self, *x, **k)
    if j.copied > 300: stop.set()
d.Writer.add = count
try: j.run(); raise SystemExit("did not stop")
except p.Cancelled: pass
d.Writer.add = add; v = p.open_view(PATH); assert v.times()[0] < j.stamp; v.close(); refused(p.Restore, PATH, T, rel, when=j.stamp)
p.save_json(p.SETTINGS, cfg); k = subprocess.Popen([sys.executable, __file__, "killed"], env=os.environ, stdout=subprocess.PIPE, text=True)
while "found" not in k.stdout.readline(): pass
time.sleep(1.2); k.kill(); k.wait(); b = p.backup_job(cfg, log=lines.append); assert b.run() == 0; print(f"after a stop at {j.copied} and a kill, {b.copied} of 1500 were left"); assert 0 < b.copied < 1500 - j.copied and tree(os.path.join(restore(), base)) == tree(S)

# a file that cannot be read keeps its older version; a file in the way of nothing
if not p.WINDOWS and os.geteuid(): pass
real_open = open
def locked(path, mode="r", *a, **k):
    if str(path).endswith("one.txt") and "r" in mode and "b" in mode: raise PermissionError(13, "in use")
    return real_open(path, mode, *a, **k)
put("one.txt", "third, but locked"); p.open = locked; j = p.backup_job(cfg, log=lines.append); assert j.run() == 1 and j.errors == 1; del p.open; assert tree(restore(rel + "/one.txt")) == {"one.txt": "second one"}

# restore tests, damage and repair
p.backup_job(cfg, log=lines.append).run(); t = p.RestoreTest(PATH, [S], log=lambda x: None); assert t.run() == 0 and t.copied == 200 == t.compared
shutil.rmtree(os.path.join(S, "many")); shutil.rmtree(os.path.join(S, "deep"), True); put("good.txt", "g" * 5000); p.backup_job(cfg, log=lines.append).run()
v = p.open_view(PATH); ident, at, size = next(d.PART.iter_unpack(v.listing(v.find(p.safe_parts(rel))[0])["good.txt"][2].parts)); v.close()
with open(PATH, "r+b") as f: f.seek(at + 30); f.write(b"rot")
t = p.RestoreTest(PATH, [S], log=lambda x: None); assert t.run() == 1 and t.errors == 1; log = sorted(x for x in os.listdir(os.path.join(p.FILE_NOTES, "logs")) if "restore-test" in x)[-1]; assert "good.txt: this part of the backup file is damaged" in open(os.path.join(p.FILE_NOTES, "logs", log), encoding="utf-8").read()
b = p.backup_job(cfg, log=lines.append); b.run(); assert b.copied == 1; assert p.RestoreTest(PATH, [S], log=lambda x: None).run() == 0

# ransomware: the good versions stay
for i in range(300): put(f"work/{i}.doc", f"letter {i}")
good = p.backup_job(cfg, log=lines.append); good.run(); good = good.stamp
for i in range(300): os.remove(os.path.join(S, "work", f"{i}.doc")); put(f"work/{i}.doc.locked", "scrambled")
time.sleep(1.1); j = p.backup_job({**cfg, "keep_days": 1}, log=lines.append); j.run(); assert j.alarm and p.open_hold(p.notes_of(PATH)) and "letter 7" in tree(restore(rel + "/work", when=good))["work/7.doc"]; assert any("not being cleaned up" in x for x in lines[-6:]); p.clear_hold(p.FILE_NOTES)

# the service and the old folder beside it
shutil.rmtree(os.path.join(S, "work")); os.makedirs(os.path.join(p.backup_root(D), "latest")); p.save_json(os.path.join(p.backup_root(D), p.MARKER), {}); v = p.Service(); threading.Thread(target=v.run, daemon=True).start(); time.sleep(.5)
def idle():
    time.sleep(.5); end = time.time() + 60
    while v.busy(): assert time.time() < end; time.sleep(.05)
p.clear_hold = p.clear_hold; v.do("run", {}); idle(); assert any("older backup in a folder" in x for x in v.lines), v.lines; i = p.backup_info(); assert i["single"] and i["file"] == os.path.getsize(PATH) and i["test"]["ok"], i
time.sleep(1.1); put("new.txt", "n"); v.do("run", {}); busy = [v.do("browse", {"path": rel}) for _ in range(5)]; idle(); assert "new.txt" in json.dumps(v.do("browse", {"path": rel}))
assert v.do("restore", {"path": rel + "/new.txt"}) == "Started"; idle(); r = p.backup_info()["restore"]; assert r["status"] == "ok" and tree(r["to"]) == {"new.txt": "n"}, r
v.do("test", {}); idle(); assert p.backup_info()["test"]["ok"]; v.ending.set(); time.sleep(1.2)
raw = open(PATH, "rb").read(); assert b"new.txt" not in raw and PW not in json.dumps([p.load_json(p.FILE_LOCK), p.load_json(p.SETTINGS)])
# a backup file of another PC is not backed up
shutil.copy(PATH, os.path.join(S, "other.den")); put("not-really.den", "text"); p.backup_job(cfg, log=lines.append).run(); got = p.look_inside(PATH, {"path": rel}); names = [x[0] for x in got["items"]]; assert "not-really.den" in names and "other.den" not in names
shutil.rmtree(T, ignore_errors=True); print("SINGLE OK", flush=True); os._exit(0)
