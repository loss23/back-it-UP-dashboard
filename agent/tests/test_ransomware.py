"""Mass changes hold the clean-up of old versions; ordinary work does not."""
import os, sys, json, shutil, tempfile, time
os.environ["HOME"] = os.environ["USERPROFILE"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import smartfox_den as p
p.ALWAYS_SKIP = []
B = tempfile.mkdtemp(); S, D = os.path.join(B, "docs"), os.path.join(B, "dst"); os.mkdir(D)
p.NOT_PERSONAL = __import__("re").compile(r"[\\/]program([\\/]|$)")


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f: f.write(text)


def run(**kw):
    time.sleep(1.1); log = []; job = p.Backup(D, [S], log=log.append, **kw); job.run(); return job, log


for i in range(400): write(f"{S}/a{i % 7}/file{i}.docx", f"text {i}")
for i in range(400): write(f"{S}/program/lib{i}.dll", f"v1 {i}")
job, _ = run(); assert not job.alarm and job.copied == 800
root = job.root; old = os.path.join(root, "history", "2001-01-01_000000")

# a normal day, and a program update that rewrites every one of its files
for i in range(60): write(f"{S}/a{i % 7}/file{i}.docx", f"edited today {i}")
for i in range(400): write(f"{S}/program/lib{i}.dll", f"version two {i}")
for i in range(100): write(f"{S}/new/photo{i}.jpg", "x")
os.makedirs(old); job, _ = run(); assert not job.alarm and not os.path.exists(old), job.alarm
# new files beside old ones (report.docx and report.docx.bak) are not a rename
for i in range(120): write(f"{S}/a{i % 7}/file{i}.docx.bak", "copy")
job, _ = run(); assert not job.alarm

# renamed and scrambled
saved = {}
for i in range(60):
    f = f"{S}/a{i % 7}/file{i}.docx"; saved[f] = open(f).read(); os.remove(f); write(f + ".locked", "#%@!" * 9)
os.makedirs(old); job, log = run(keep_days=7)
assert "ransomware" in job.alarm and os.path.exists(old), job.alarm; print(job.alarm)
assert any(l.startswith("WARNING: unusual") for l in log)
rel = p.mirror_name(S)
for f, text in saved.items():                      # the good copies are all still there
    assert open(os.path.join(job.history, rel, os.path.relpath(f, S))).read() == text
job, _ = run(keep_days=7); assert not job.alarm and os.path.exists(old)          # held until answered
assert p.open_hold(root)["why"]; p.clear_hold(root); assert not p.open_hold(root)
job, _ = run(keep_days=7); assert os.path.exists(old)                            # and a week longer
h = p.load_json(os.path.join(root, p.HOLD)); h["cleared"] -= 8 * 86400; p.save_json(os.path.join(root, p.HOLD), h)
run(keep_days=7); assert not os.path.exists(old)

# rewritten in place under the same names
for i in range(60, 400): write(f"{S}/a{i % 7}/file{i}.docx", "scrambled" * 5)
job, _ = run(); print(job.alarm); assert "changed or removed" in job.alarm
# no room for the scrambled copies: nothing is touched, and it still warns
os.remove(os.path.join(root, p.HOLD))
for i in range(60, 400): write(f"{S}/a{i % 7}/file{i}.docx", "again" * 40)
keep = shutil.disk_usage; p.shutil.disk_usage = lambda _: type("U", (), {"free": 100})
try: run(); raise SystemExit("should have failed")
except p.BackupError as exc: assert "Unusual changes" in str(exc) and p.open_hold(root)
p.shutil.disk_usage = keep
shutil.rmtree(B); print("RANSOMWARE OK")
