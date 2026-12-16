"""Going back in time, weekly restore tests, and looking inside and restoring for the dashboard. Runs anywhere."""
import datetime as dt, json, os, random, shutil, stat, sys, tempfile, threading, time
T = tempfile.mkdtemp(); os.environ["HOME"] = os.environ["USERPROFILE"] = T; os.environ["DEN_TEST_DATA"] = os.path.join(T, "data")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import smartfox_den as p
p.ALWAYS_SKIP = []; p.Snapshots.possible = staticmethod(lambda: False); p.NOT_PERSONAL = __import__("re").compile("^$")
S, D = os.path.join(T, "src"), os.path.join(T, "dst"); os.mkdir(S); os.mkdir(D)
def put(path, text):
    path = os.path.join(S, *path.split("/")); os.makedirs(os.path.dirname(path), exist_ok=True); open(path, "w", encoding="utf-8").write(text)
def tree(top):
    return {os.path.relpath(os.path.join(a, f), top).replace(os.sep, "/"): open(os.path.join(a, f), encoding="utf-8").read() for a, _, fs in os.walk(top) for f in fs}
clock = [dt.datetime(2026, 5, 1, 20, 0, 0)]                 # a new time for every backup, without waiting
def backup(**k):
    clock[0] += dt.timedelta(hours=1); j = p.Backup(D, [S], keep_days=0, log=lambda t: None, **k)
    j.stamp = clock[0].strftime(p.STAMP); j.history = os.path.join(j.root, "history", j.stamp); assert j.run() == 0; return j.stamp
M = p.mirror_name(S); rel = M.replace(os.sep, "/")
def restore(only=rel, **k):
    to = tempfile.mkdtemp(dir=T); j = p.Restore(D, to, only, flat=True, log=lambda t: None, **k); assert j.run() == 0; return to
def refused(work, *a, **k):
    try: work(*a, **k)
    except p.BackupError as e: return str(e)
    raise SystemExit(f"allowed: {a} {k}")

# random days at the office: files and folders come, change, go and swap places
random.seed(5); states, names, n = {}, ["a", "b", "ü n", "a/x", "a/y/z", "b/c", "b/c/d", "deep/er/est"], 0
for day in range(40):
    for _ in range(random.randrange(5)):
        path = os.path.join(S, *random.choice(names).split("/")); n += 1; parent = os.path.dirname(path)
        try:
            if random.random() < .35: shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
            else:
                if os.path.isdir(path): shutil.rmtree(path)
                os.makedirs(parent, exist_ok=True); open(path, "w").write(f"version {n} " + "x" * n)
        except OSError: pass
    put("always.txt", "here"); states[backup()] = tree(S)
assert len({json.dumps(s, sort_keys=True) for s in states.values()}) > 25
extra = 0
for stamp, want in states.items():
    to = restore(when=stamp); got = tree(os.path.join(to, os.path.basename(S)))
    for name, text in want.items(): assert got.get(name) == text, (stamp, name, got.get(name), text)
    later = set().union(*(s for t, s in states.items() if t > stamp))
    assert set(got) - set(want) <= later, (stamp, set(got) - set(want)); extra += len(set(got) - set(want)); shutil.rmtree(to)
now = tree(os.path.join(restore(), os.path.basename(S))); assert now == states[max(states)]
root = p.backup_root(D); assert p.View.points(root) == sorted(states, reverse=True); print(len(states), "points in time right,", extra, "newer files along")

# one file, as it was
put("one.txt", "first"); first = backup(); put("one.txt", "second one"); backup()
to = restore(rel + "/one.txt", when=first); assert tree(to) == {"one.txt": "first"}; assert tree(restore(rel + "/one.txt")) == {"one.txt": "second one"}
# the older way, with all folders above it, still works
to = tempfile.mkdtemp(dir=T); p.Restore(D, to, rel, log=lambda t: None).run(); assert tree(os.path.join(to, M))["one.txt"] == "second one"
# unfinished backups and cleaned-up history cannot be chosen
open(os.path.join(root, "logs", "2026-04-01_000000.log"), "w").write("Backing up\nFAILED: x\n"); assert "2026-04-01_000000" not in p.View.points(root)
for bad in ("2026-04-01_000000", "2001-01-01_000000", "x", "../logs"): refused(p.Restore, D, to, rel, when=bad)
old = sorted(states)[3]; p.save_json(os.path.join(root, p.MARKER), {**p.load_json(os.path.join(root, p.MARKER)), "pruned": old}); assert min(p.View.points(root)) == old; refused(p.Restore, D, to, rel, when=sorted(states)[0])
mark = p.load_json(os.path.join(root, p.MARKER)); older = {k: x for k, x in mark.items() if k != "pruned"}; p.save_json(os.path.join(root, p.MARKER), older)
assert min(p.View.points(root)) == min(os.listdir(os.path.join(root, "history")))          # an older version's backup
os.rename(os.path.join(root, "history"), os.path.join(root, "h")); assert len(p.View.points(root)) == 1; os.rename(os.path.join(root, "h"), os.path.join(root, "history")); p.save_json(os.path.join(root, p.MARKER), mark)
j = p.Backup(D, [S], keep_days=30, log=lambda t: None); j._prune(); assert p.load_json(os.path.join(root, p.MARKER))["pruned"] >= old or not os.listdir(os.path.join(root, "history"))
# no way out of the backup
outside = os.path.join(T, "private.txt"); open(outside, "w").write("no")
for bad in ("..", "../logs", rel + "/../../../logs", "/etc", rel + "/nope", "a\0b"): refused(p.Restore, D, to, bad); refused(p.look_inside, D, {"path": bad})
refused(p.Restore, D, os.path.join(root, "x"), rel); refused(p.look_inside, D, {"path": 5}); refused(p.look_inside, os.path.join(T, "gone"), {})
if hasattr(os, "symlink") and not p.WINDOWS:
    os.symlink(T, os.path.join(root, "latest", M, "way-out")); refused(p.look_inside, D, {"path": rel + "/way-out"}); assert "way-out" not in json.dumps(p.look_inside(D, {"path": rel})); os.remove(os.path.join(root, "latest", M, "way-out"))

# looking inside
seen = p.look_inside(D, {"path": rel}); items = {i[0]: i for i in seen["items"]}; assert items["one.txt"][1] == 10 and seen["path"] == rel and seen["points"]
assert [i[1] is None for i in seen["items"]] == sorted((i[1] is None for i in seen["items"]), reverse=True)
assert len(p.look_inside(D, {})["items"]) == 1
many = os.path.join(root, "latest", M, "many"); os.mkdir(many)
for i in range(900): open(os.path.join(many, f"{'é' * 80}{i}"), "w").close()
seen = p.look_inside(D, {"path": rel + "/many"}); assert seen["more"] and 20 < len(seen["items"]) < 900 and len(json.dumps(seen)) < 45_000; shutil.rmtree(many)

# restore tests
p.SPARE_BYTES = 0
def check(**k): j = p.RestoreTest(D, [S], log=lambda t: None); code = j.run(); assert not os.path.exists(os.path.join(p.PRIVATE, "restore-test")); return j, code
for i in range(350): put(f"docs/{i}.txt", f"text {i}")
backup(); j, code = check(); assert code == 0 and j.copied == 200 and j.compared == 200 and not j.errors
before = tree(S); put("docs/1.txt", "changed since the backup"); j, code = check(); assert code == 0 and j.compared >= j.copied - 1
assert os.path.exists(os.path.join(S, "docs", "2.txt")) and {k: v for k, v in tree(S).items() if k != "docs/1.txt"} == {k: v for k, v in before.items() if k != "docs/1.txt"}
shutil.rmtree(os.path.join(S, "docs")); backup(); put("docs/a.txt", "the good text"); backup()
rotten = os.path.join(root, "latest", M, "docs", "a.txt"); info = os.stat(rotten); open(rotten, "w").write("the bad! text"); os.utime(rotten, ns=(info.st_atime_ns, info.st_mtime_ns))
j, code = check(); assert code == 1 and j.errors == 1; logs = sorted(n for n in os.listdir(os.path.join(root, "logs")) if n.endswith("-restore-test.log")); assert "a.txt" in open(os.path.join(root, "logs", logs[-1]), encoding="utf-8").read()
assert not any("restore" in x for x in p.View.points(root))
backup(); assert open(rotten).read() == "the good text" and check()[1] == 0          # the next backup repairs it

# the service: tests after a backup once a week, and what the dashboard is told
p.save_json(p.SETTINGS, {"dest": D, "sources": [S], "keep_days": 30}); v = p.Service(); threading.Thread(target=v.run, daemon=True).start()
def idle():
    time.sleep(.5); end = time.time() + 60
    while v.busy(): assert time.time() < end; time.sleep(.05)
time.sleep(.5); assert p.backup_info()["test"] is None and {"run", "test", "browse", "restore"} <= set(v.can())
v.do("run", {}); idle(); t = p.backup_info()["test"]; assert t["ok"] and t["files"] and t["age"] < 5 and not t["reason"], t; assert not v.test_due()
v.do("run", {}); idle(); assert p.backup_info()["test"]["id"] == t["id"]                       # not again this week
p.save_json(p.TESTED, {**p.load_json(p.TESTED), "when": time.time() - 7 * 86400}); assert v.test_due(); v.do("run", {}); idle(); assert p.backup_info()["test"]["id"] != t["id"]
open(rotten, "w").write("the bad! text"); os.utime(rotten, ns=(os.stat(os.path.join(S, "docs", "a.txt")).st_mtime_ns,) * 2)
v.do("test", {}); idle(); t = p.backup_info()["test"]; assert not t["ok"] and "could not be restored" in t["reason"] and "a.txt" not in json.dumps([t, v.lines]); assert "FAILED" in v.note["title"]; print(t["reason"])
shutil.copy2(os.path.join(S, "docs", "a.txt"), rotten)
assert v.do("restore", {"path": rel + "/docs", "when": ""}) == "Started"; idle(); r = p.backup_info()["restore"]; assert r["status"] == "ok" and r["files"] == 1 and tree(r["to"]) == {"docs/a.txt": "the good text"}, r
assert p.WINDOWS or stat.S_IMODE(os.stat(r["to"]).st_mode) == 0o700; assert "docs" not in json.dumps([v.lines, p.load_json(p.STATUS)])
time.sleep(1.1); v.do("restore", {"path": rel + "/gone"}); idle(); r = p.backup_info()["restore"]; assert r["status"] == "failed" and not r["to"] and "not in the backup" in r["reason"]
for bad in ({}, {"path": ""}, {"path": "/"}, {"path": ".."}, {"path": 3}, {"path": rel, "when": 1}, {"path": "x" * 2000}): refused(v.do, "restore", bad)
assert v.do("browse", {"path": rel})["items"]; assert p.backup_info()["size"] >= p.backup_info()["free"]
p.save_json(p.SETTINGS, {"dest": D + "gone", "sources": [S]}); v.do("test", {}); idle(); assert "drive connected" in p.backup_info()["test"]["reason"]
v.ending.set(); time.sleep(1.5)
if p.WINDOWS:
    found = p.check_disks(); print("drives:", p.load_json(p.DISKS)); assert isinstance(found, list) and p.load_json(p.DISKS)["checked"] >= 1
    home = os.path.join(os.environ["SystemDrive"] + "\\", "Users", os.environ["USERNAME"]); sid = p.owner_of("C/Users/" + os.environ["USERNAME"] + "/Documents"); print(home, sid); assert sid and sid.startswith("S-1-5-21"); assert p.owner_of("C/Users") is None and p.owner_of("C") is None and p.owner_of("C/Users/" + os.environ["USERNAME"][:-1]) is None
shutil.rmtree(T, ignore_errors=True); print("RESTORE OK", flush=True); os._exit(0)
