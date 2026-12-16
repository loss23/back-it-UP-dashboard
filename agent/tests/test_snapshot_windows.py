"""On real Windows, as administrator: a file nobody else may read is still backed up, and nothing is left behind."""
import ctypes, os, shutil, subprocess, sys, tempfile
T = tempfile.mkdtemp(dir="C:\\"); os.environ["USERPROFILE"] = T
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import smartfox_den as p
S, D = os.path.join(T, "src"), os.path.join(T, "dst"); os.makedirs(S + "\\node_modules"); os.mkdir(D)
open(S + "\\plain.txt", "w").write("plain"); open(S + "\\mail.pst", "w").write("precious mail"); open(S + "\\node_modules\\x", "w").write("x")
k = ctypes.windll.kernel32; k.CreateFileW.restype = ctypes.c_void_p
h = k.CreateFileW(S + "\\mail.pst", 0xC0000000, 0, None, 3, 0, None); assert h != ctypes.c_void_p(-1).value
try: open(S + "\\mail.pst").read(); raise SystemExit("the file was not locked")
except PermissionError: pass
count = lambda: int(p.powershell("@(Get-CimInstance Win32_ShadowCopy).Count"))
before, log = count(), []
job = p.Backup(D, [S], log=log.append, excludes=[S + "\\node_modules"]); print(job.run(), *log, sep="\n")
M = os.path.join(job.latest, p.mirror_name(S)); assert open(M + "\\mail.pst").read() == "precious mail" and job.errors == 0
assert not os.path.exists(M + "\\node_modules") and count() == before and "GLOBALROOT" not in "".join(log)
# without a snapshot the same file is skipped, reported under its real name, and the good copy stays
p.Snapshots.possible = staticmethod(lambda: False); os.utime(S + "\\plain.txt"); job = p.Backup(D, [S], log=log.append); job.run()
# a crash leaves one behind; the next start removes that one only
p.Snapshots.possible = staticmethod(lambda: True); s = p.Snapshots(print); s.of(S); assert count() == before + 1; p.Snapshots.forget_old(); assert count() == before
k.CloseHandle(ctypes.c_void_p(h))
# Windows stalls right after making one: it is removed and the backup goes on without it
real, notes = p.subprocess.run, []
def stall(args, **kw):
    out = real(args, **kw)
    if "timeout" in kw and '"DeviceObject"' in (out.stdout or ""): raise p.subprocess.TimeoutExpired(args, 1, output=out.stdout)
    return out
p.subprocess.run = stall; s = p.Snapshots(notes.append); assert s.of(S) is None and "too long" in notes[0]; p.subprocess.run = real; assert count() == before, count()
# the daily task for a copy run by hand
p.save_json(p.SETTINGS, {"dest": D, "sources": [S]}); print(p.schedule("03:30")); q = "(Get-ScheduledTask -TaskName 'PC Backup').Triggers[0].StartBoundary"
assert "03:30" in p.powershell(q); p.schedule("off"); assert "PC Backup" not in p.powershell("Get-ScheduledTask | Select-Object -ExpandProperty TaskName")
p.start_with_windows(True); assert p.TRAY_TASK in p.powershell("Get-ScheduledTask | Select-Object -ExpandProperty TaskName"); p.start_with_windows(False)
shutil.rmtree(T, ignore_errors=True); print("SNAPSHOT OK")
