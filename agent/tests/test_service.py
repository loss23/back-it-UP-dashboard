"""The service's own logic: the clock, requests, what it tells everyone, and the dashboard commands."""
import datetime as dt, json, os, shutil, sys, tempfile, threading, time
T = tempfile.mkdtemp(); os.environ["HOME"] = os.environ["USERPROFILE"] = T; os.environ["DEN_TEST_DATA"] = os.path.join(T, "data")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import smartfox_den as p
assert p.INSTALLED and p.HOME_DIR == os.path.join(T, "data")
p.ALWAYS_SKIP = []; p.NOT_PERSONAL = __import__("re").compile("^$")
D = p.Service.due; at = lambda h, m=0, day=10: dt.datetime(2026, 5, day, h, m)
plan = lambda fired, time="20:00": {"time": time, "fired": fired.timestamp()}
assert not D(plan(at(20, 1, 9)), at(19, 59)) and D(plan(at(20, 1, 9)), at(20, 0))        # on time
assert not D(plan(at(20, 0)), at(23, 0)) and not D(plan(at(20, 0)), at(8, 0, 11))          # once
assert D(plan(at(20, 0, 8)), at(8, 0))                                                    # was off last night
assert not D({"time": "off"}) and not D({}) and not D({"time": "bad", "fired": 0})
S, B = os.path.join(T, "src"), os.path.join(T, "dst"); os.mkdir(S); os.mkdir(B)
for i in range(300): open(f"{S}/secret-name-{i}.txt", "w").write("x" * 100)
p.save_json(p.SETTINGS, {"dest": B, "sources": [S], "keep_days": 30}); p.save_json(p.SCHEDULE, {"time": "00:00", "fired": time.time()})
v = p.Service(); th = threading.Thread(target=v.run); th.start()
def stop(*why):
    import traceback; traceback.print_exception(*why); sys.stdout.flush(); sys.stderr.flush(); os._exit(1)
sys.excepthook = stop                      # the service thread must not keep a failed test alive
def wait(test, n=150):
    end = time.time() + n
    while time.time() < end:
        st = p.load_json(p.STATUS)
        if test(st): return st
        time.sleep(0.1)
    raise AssertionError(f"waited for nothing: {st}")
st = wait(lambda s: s.get("state") == "idle"); assert st["version"] == p.VERSION
# anyone may ask for a backup; other names and folders are only swept away
p.ask_service("run"); p.ask_service("evil"); open(os.path.join(p.INBOX, "update"), "w").close(); os.mkdir(os.path.join(p.INBOX, "d"))
st = wait(lambda s: s.get("run") == 1 and s["state"] == "idle"); assert any(l.startswith("Done. 300") for l in st["lines"]), st
assert "secret-name" not in json.dumps(st) and not os.listdir(p.INBOX) and p.load_json(p.LAST_RUN)["result"] == "ok"
assert st["note"] is None                                                                  # fine = quiet unless asked
# missed while the PC was off
p.save_json(p.SCHEDULE, {"time": "00:00", "fired": time.time() - 3 * 86400}); wait(lambda s: s.get("run") == 2 and s["state"] == "idle"); time.sleep(2.5)
assert p.load_json(p.STATUS)["run"] == 2 and time.time() - p.load_json(p.SCHEDULE)["fired"] < 60
# ransomware: everyone sees a note, the dashboard hears, and clearing works
for i in range(300): open(f"{S}/secret-name-{i}.txt", "w").write("scrambled" * 9)
assert v.do("run", {}) == "Started"; st = wait(lambda s: s.get("run") == 3 and s["state"] == "idle" and s["note"])
assert "unusual" in st["note"]["title"] and st["hold"]; info = p.backup_info(); assert info["service"] and info["hold"]["why"] and info["free"]
assert "clear_alarm" in v.can() and "Cleared" in v.do("clear_alarm", {}); assert not p.backup_info()["hold"]
try: v.do("clear_alarm", {}); raise SystemExit("cleared twice")
except p.BackupError: pass
# commands
assert "20:15" in v.do("schedule", {"time": "20:15"}) and p.load_json(p.SCHEDULE)["time"] == "20:15"
for bad in ("1.2", "9.9.9; x", None, {}):
    try: v.do("update", {"version": bad}); raise SystemExit(bad)
    except p.BackupError: pass
assert "Already" in v.do("update", {"version": "1.0.0"}) and not v.updating
# a drive that is missing is a failure everyone can see
p.save_json(p.SETTINGS, {"dest": B + "gone", "sources": [S]}); v.do("run", {}); st = wait(lambda s: s.get("run") == 4 and s["state"] == "idle"); wait(lambda s: "FAILED" in s["note"]["title"])
# an update that did not take
p.save_json(p.UPDATE_NOTE, {"to": "9.0.0", "from": p.VERSION}); v.after_update(); assert "kept" in p.backup_info()["update_error"]
p.save_json(p.UPDATE_NOTE, {"to": p.VERSION}); v.after_update(); assert not p.backup_info()["update_error"]
# stopping in the middle
big = os.path.join(S, "big"); f = open(big, "wb"); f.truncate(3 << 30); f.close(); p.save_json(p.SETTINGS, {"dest": B, "sources": [S]})
v.do("run", {}); wait(lambda s: s["state"] == "running" and s["done"]); v.ending.set(); th.join(15); assert not th.is_alive()
for a, b in ((r"\\nas\backups\den", r"\\nas\backups"), (r"\\?\C:\x", None), (r"C:\x", None), ("", None), (None, None)): assert p.share_of(a) == b
p.save_share("OFFICE\\den", "pa ss"); assert p.load_share() == ("OFFICE\\den", "pa ss") and "pa ss" not in open(p.SHARE).read()
shutil.rmtree(T); print("SERVICE OK")
