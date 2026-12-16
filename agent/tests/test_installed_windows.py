"""The whole life of an installed copy, on real Windows as administrator.

Expects the test builds made by .github/workflows/windows-app.yml in %DEN_BUILDS%: 1.3.0, 1.4.0 and a
broken 1.5.0, signed with a throwaway key, plus 1.4.1 signed with a wrong one.
"""
import ctypes, http.server, json, os, shutil, subprocess, sys, threading, time, uuid
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import smartfox_den as p
import traceback
os.environ.pop("PSModulePath", None)                   # the runner's PowerShell 7 paths confuse Windows PowerShell
def stop(*why): traceback.print_exception(*why); sys.stdout.flush(); sys.stderr.flush(); os._exit(1)
sys.excepthook = stop
BUILDS = os.environ["DEN_BUILDS"]; T = "C:\\DenTest"; DATA = os.path.join(os.environ["ProgramData"], "SmartFox Den"); PROG = os.path.join(os.environ["ProgramFiles"], "SmartFox Den")
TOKEN, queue, jobs, results, seen = "tok-" + uuid.uuid4().hex, [], [], {}, {}


class Dash(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def send(self, data, code=200):
        self.send_response(code); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def do_GET(self):                                  # stands in for GitHub releases
        path = os.path.join(BUILDS, *self.path.strip("/").split("/"))
        self.send(open(path, "rb").read()) if os.path.isfile(path) else self.send(b"", 404)
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.headers["Authorization"] != "Bearer " + TOKEN: return self.send(b'{"error":"who?"}', 401)
        seen.update(body); seen["at"] = time.time(); jobs.extend(body.get("jobs", []))
        for r in body.get("results", []): results[r["id"]] = r
        give = [c for c in queue if c["kind"] in body.get("can", [])]
        for c in give: queue.remove(c)
        self.send(json.dumps({"commands": give, "client": "Test", "name": "x"}).encode())


threading.Thread(target=http.server.ThreadingHTTPServer(("127.0.0.1", 9321), Dash).serve_forever, daemon=True).start()
step = lambda text: print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)
def read(name): return p.load_json(os.path.join(DATA, name))
def wait(what, test, n=100):
    end = time.time() + n
    while time.time() < end:
        got = test()
        if got: return got
        time.sleep(0.5)
    print("status:", json.dumps(read("status.json"), indent=1)[:3000], "\nseen:", {k: v for k, v in seen.items() if k != "jobs"}, "\njobs:", jobs, "\nresults:", results)
    for f in ("install-error.txt", "private\\service-error.log"):
        f = os.path.join(DATA, f); print(f, open(f).read() if os.path.exists(f) else "-")
    print("gave up waiting: " + what, flush=True); os._exit(1)
def command(kind, **args):
    c = {"id": str(uuid.uuid4()), "kind": kind, "args": args}; queue.append(c); r = wait("answer to " + kind, lambda: results.get(c["id"])); print("   ", kind, "->", r["ok"], r["message"]); return r
def setup(version): return subprocess.run([os.path.join(BUILDS, "v" + version, f"SmartFox-Den-Setup-{version}.exe"), "/S"]).returncode
def sc(*a): return subprocess.run(["sc.exe", *a], capture_output=True, text=True).stdout
def backup(expect="ok"):
    n = len(jobs); command("run"); wait("a finished backup", lambda: len(jobs) > n); assert jobs[-1]["status"] == expect, jobs[-1]; return jobs[-1]

shutil.rmtree(T, ignore_errors=True); os.makedirs(T + "\\docs"); os.makedirs(T + "\\backup")
for i in range(300): open(f"{T}\\docs\\report{i}.docx", "w").write(f"report {i}")
open(T + "\\docs\\mail.pst", "w").write("open in Outlook")
k = ctypes.windll.kernel32; k.CreateFileW.restype = ctypes.c_void_p; k.CreateFileW(T + "\\docs\\mail.pst", 0xC0000000, 0, None, 3, 0, None)
# the settings of a copy that was run by hand until now
p.save_json(p.SETTINGS, {"dest": T + "\\backup", "sources": [T + "\\docs"], "keep_days": 30, "exclude": []})
p.save_json(p.DASHBOARD, {"url": "http://127.0.0.1:9321", "client": "Test", "token": p.base64.b64encode(p.dpapi(TOKEN.encode(), True)).decode()})
p.save_alerts({**p.ALERT_DEFAULTS, "to": "a@b.co", "server": "localhost", "port": 1, "user": "me@b.co", "password": "mail-secret"}); p.schedule("03:30")

step("a folder planted by someone else is not trusted")
os.makedirs(DATA); p.save_json(os.path.join(DATA, "settings.json"), {"dest": "\\\\evil\\share"})
subprocess.run(["net", "user", "den-user", "Den-Pass-9431!", "/add"], check=True, capture_output=True); subprocess.run(["icacls", DATA, "/setowner", "den-user", "/T"], check=True, capture_output=True)

step("install 1.3.0"); code = setup("1.3.0")
if code: wait(f"setup to succeed (code {code})", lambda: False, 1)
assert "RUNNING" in sc("query", p.SERVICE) and "LocalSystem" in sc("qc", p.SERVICE) and read("settings.json")["dest"] == T + "\\backup"
wait("first contact with the moved key", lambda: seen.get("version") == "1.3.0"); assert seen["info"]["service"] and seen["info"]["schedule"] == "03:30", seen
assert not os.path.exists(p.DASHBOARD) and "PC Backup" not in p.powershell("Get-ScheduledTask | Select-Object -ExpandProperty TaskName")
assert "mail-secret" not in open(os.path.join(DATA, "private", "alerts.json")).read()

step("what an ordinary user can and cannot do")
test = f"""
$r = @{{}}
function Try-It($n, $b) {{ try {{ & $b | Out-Null; $r[$n] = 'yes' }} catch {{ $r[$n] = 'no' }} }}
$ErrorActionPreference = 'Stop'
Try-It 'read status' {{ Get-Content '{DATA}\\status.json' }}
Try-It 'ask for a backup' {{ [IO.File]::Open('{DATA}\\inbox\\run', 'CreateNew').Close() }}
Try-It 'read private' {{ Get-ChildItem '{DATA}\\private' }}
Try-It 'change settings' {{ Set-Content '{DATA}\\settings.json' 'x' }}
Try-It 'plant a file' {{ Set-Content '{DATA}\\x.json' 'x' }}
Try-It 'swap settings' {{ Rename-Item '{DATA}\\settings.json' 'old.json' }}
Try-It 'change the program' {{ Set-Content '{PROG}\\1.3.0\\SmartFox Den.exe' 'x' }}
Try-It 'read the backup' {{ Get-ChildItem '{T}\\backup\\PC-Backup-{os.environ["COMPUTERNAME"]}' }}
Try-It 'stop the service' {{ Stop-Service SmartFoxDen }}
$r | ConvertTo-Json | Set-Content 'C:\\Users\\Public\\den-result.json'
"""
open("C:\\Users\\Public\\den-test.ps1", "w").write(test); n = len(jobs)
run_as = ("$c = New-Object Management.Automation.PSCredential('den-user', (ConvertTo-SecureString 'Den-Pass-9431!' -AsPlainText -Force)); "
          "Start-Process powershell -Credential $c -WorkingDirectory C:\\Users\\Public -ArgumentList '-NoProfile -ExecutionPolicy Bypass -File C:\\Users\\Public\\den-test.ps1' -Wait")
backup(); n = len(jobs); subprocess.run(["powershell", "-NoProfile", "-Command", run_as], check=True)
r = json.load(open("C:\\Users\\Public\\den-result.json", encoding="utf-8-sig")); print("   ", r); assert {x for x, y in r.items() if y == "yes"} == {"read status", "ask for a backup"}, r
wait("the user's backup", lambda: len(jobs) > n)

step("the file that is open was copied, by the service")
L = f"{T}\\backup\\PC-Backup-{os.environ['COMPUTERNAME']}\\latest\\C\\DenTest\\docs"; assert open(L + "\\mail.pst").read() == "open in Outlook" and len(os.listdir(L)) == 301 and jobs[0]["skipped"] == 0 and jobs[0]["copied"] == 301

step("a restore test ran after the first backup, and another on request")
t = wait("the first restore test", lambda: (seen.get("info") or {}).get("test")); print("   ", t); assert t["ok"] and t["files"] == 200 and t["compared"] >= 199, t
assert command("test")["ok"]; wait("the second restore test", lambda: seen["info"]["test"]["id"] != t["id"] and seen["info"]["test"]["ok"])
wait("the drives to be checked", lambda: os.path.exists(os.path.join(DATA, "private", "disks.json")), 150); print("   ", read("private\\disks.json")); assert read("private\\disks.json")["checked"] >= 1 and seen["info"]["size"] > seen["info"]["free"] > 0

step("look inside and restore an earlier version from the dashboard")
open(T + "\\docs\\report7.docx", "w").write("spoiled!!"); time.sleep(1.1); backup(); r = command("browse", path="C/DenTest/docs"); d = r["data"]; assert len(d["items"]) == 301 and len(d["points"]) >= 2, d
assert command("restore", path="C/DenTest/docs", when=d["points"][1])["ok"]; r = wait("the restore", lambda: seen["info"].get("restore")); print("   ", r)
assert r["status"] == "ok" and r["files"] == 301 and r["to"].startswith("C:\\Restored files ") and open(r["to"] + "\\docs\\report7.docx").read() == "report 7" and open(T + "\\docs\\report7.docx").read() == "spoiled!!"
assert not command("restore", path="..")["ok"] and not command("browse", path="C/../../logs")["ok"]
os.makedirs("C:\\Users\\den-user", exist_ok=True); mine = "C:\\Users\\den-user\\papers"; subprocess.run(["powershell", "-NoProfile", "-Command", run_as.replace("den-test.ps1", "none.ps1")], capture_output=True)
os.makedirs(mine, exist_ok=True); open(mine + "\\will.txt", "w").write("my papers"); p.save_json(os.path.join(DATA, "settings.json"), {"dest": T + "\\backup", "sources": [T + "\\docs", mine], "keep_days": 30}); backup()
first = r["id"]; command("restore", path="C/Users/den-user/papers"); m = wait("their restore", lambda: seen["info"]["restore"]["id"] != first and seen["info"]["restore"]); assert m["status"] == "ok", m
open("C:\\Users\\Public\\den-test.ps1", "w").write(f"""
$ErrorActionPreference = 'Stop'; $r = @{{}}
function Try-It($n, $b) {{ try {{ & $b | Out-Null; $r[$n] = 'yes' }} catch {{ $r[$n] = 'no' }} }}
Try-It 'read my own' {{ if ((Get-Content '{m["to"]}\\papers\\will.txt') -ne 'my papers') {{ throw 'x' }} }}
Try-It 'write there' {{ Set-Content '{m["to"]}\\papers\\x.txt' 'x' }}
Try-It 'read other files' {{ Get-ChildItem '{r["to"]}\\docs' }}
$r | ConvertTo-Json | Set-Content 'C:\\Users\\Public\\den-result.json'
"""); os.remove("C:\\Users\\Public\\den-result.json"); subprocess.run(["powershell", "-NoProfile", "-Command", run_as], check=True)
got = json.load(open("C:\\Users\\Public\\den-result.json", encoding="utf-8-sig")); print("   ", got); assert got == {"read my own": "yes", "write there": "no", "read other files": "no"}, got
p.save_json(os.path.join(DATA, "settings.json"), {"dest": T + "\\backup", "sources": [T + "\\docs"], "keep_days": 30})

step("daily time, missed while off"); n = len(jobs); assert command("schedule", time="00:01")["ok"]
f = os.path.join(DATA, "schedule.json"); p.save_json(f, {"time": "00:01", "fired": time.time() - 3 * 86400}); wait("the missed backup", lambda: len(jobs) > n)

step("ransomware"); 
for i in range(300): os.rename(f"{T}\\docs\\report{i}.docx", f"{T}\\docs\\report{i}.docx.locked")
j = backup(); assert "ransomware" in j["alarm"]; wait("the warning", lambda: (seen.get("info") or {}).get("hold")); assert command("clear_alarm")["ok"]; wait("the all-clear", lambda: not seen["info"]["hold"])

step("a network share with its own password")
subprocess.run(["net", "user", "den-nas", "Nas-Pass-7712!", "/add"], check=True, capture_output=True); os.makedirs(T + "\\nas")
subprocess.run(["icacls", T + "\\nas", "/grant", "den-nas:(OI)(CI)F"], check=True, capture_output=True); subprocess.run(["net", "share", "dentest=" + T + "\\nas", "/grant:den-nas,FULL"], check=True, capture_output=True)
host = os.environ["COMPUTERNAME"]; code = f"import sys; sys.path.insert(0, {os.path.dirname(p.__file__)!r}); import smartfox_den as p; p.save_share({host + chr(92) + 'den-nas'!r}, 'Nas-Pass-7712!')"
subprocess.run([sys.executable, "-c", code], env={**os.environ, "DEN_TEST_DATA": DATA}, check=True)
p.save_json(os.path.join(DATA, "settings.json"), {"dest": f"\\\\{host}\\dentest", "sources": [T + "\\docs"], "keep_days": 30}); j = backup(); assert j["copied"] == 301 and os.path.isdir(f"{T}\\nas\\PC-Backup-{host}\\latest")
subprocess.run(["net", "user", "den-nas", "Changed-Pass-1!"], check=True, capture_output=True); p.powershell("Get-SmbSession | Close-SmbSession -Force"); time.sleep(20); j = backup("failed"); print("   ", j["reason"]); assert "sign in" in j["reason"]
p.save_json(os.path.join(DATA, "settings.json"), {"dest": T + "\\backup", "sources": [T + "\\docs"], "keep_days": 30})

step("everything in one encrypted file, on the share")
one = f"import sys; sys.path.insert(0, {os.path.dirname(p.__file__)!r}); import smartfox_den as p; "
inside = lambda code: subprocess.run([sys.executable, "-c", one + code], env={**os.environ, "DEN_TEST_DATA": DATA}, check=True)
inside(f"p.save_share({host + chr(92) + 'den-nas'!r}, 'Changed-Pass-1!')")       # corrected after the failure above
p.save_json(os.path.join(DATA, "settings.json"), {"dest": f"\\\\{host}\\dentest", "sources": [T + "\\docs"], "keep_days": 30, "single": True}); j = backup("failed"); assert "no password yet" in j["reason"], j
inside(f"p.lock_for(p.den_path({T + chr(92) + 'nas'!r}), lambda q: 'correct horse battery')"); j = backup(); den = f"{T}\\nas\\{host}.den"; print("   ", j["copied"], os.path.getsize(den)); assert j["copied"] == 301 and os.path.getsize(den) < 5_000_000
assert seen["info"]["single"] and seen["info"]["file"] == os.path.getsize(den); first = command("browse", path="")["data"]["points"][0]
open(T + "\\docs\\report9.docx.locked", "w").write("changed!!"); time.sleep(1.1); assert backup()["copied"] == 1; d = command("browse", path="C/DenTest/docs")["data"]; assert len(d["items"]) == 301 and d["points"][1] == first
old = (seen["info"].get("restore") or {}).get("id"); assert command("restore", path="C/DenTest/docs", when=first)["ok"]; r = wait("the restore from the file", lambda: seen["info"]["restore"]["id"] != old and seen["info"]["restore"]); assert r["status"] == "ok" and r["files"] == 301 and open(r["to"] + "\\docs\\report9.docx.locked").read() == "report 9", r
old = seen["info"]["test"]["id"]; assert command("test")["ok"]; t = wait("the test of the file", lambda: seen["info"]["test"]["id"] != old and seen["info"]["test"]); assert t["ok"] and t["compared"] >= 199, t
done = subprocess.run([sys.executable, p.__file__, "restore", "--dest", den, "--to", T + "\\elsewhere", "--only", "C/DenTest/docs/report9.docx.locked"], env={**os.environ, "DEN_TEST_DATA": T + "\\other-pc", "DEN_PASSWORD": "correct horse battery"}, capture_output=True, text=True); assert done.returncode == 0 and open(T + "\\elsewhere\\C\\DenTest\\docs\\report9.docx.locked").read() == "changed!!", done.stdout + done.stderr
assert subprocess.run([sys.executable, p.__file__, "restore", "--dest", den, "--to", T + "\\no"], env={**os.environ, "DEN_TEST_DATA": T + "\\other-pc", "DEN_PASSWORD": "wrong horse battery"}, capture_output=True).returncode == 2
print("    local, only for administrators"); p.save_json(os.path.join(DATA, "settings.json"), {"dest": T + "\\backup", "sources": [T + "\\docs"], "keep_days": 30, "single": True}); assert backup()["copied"] == 301; acl = subprocess.run(["icacls", f"{T}\\backup\\{host}.den"], capture_output=True, text=True).stdout; print(acl); assert "Users" not in acl and "SYSTEM" in acl

step("a drive letter that belongs to a person's sign-in")
import winreg
with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Network\\Q") as k: winreg.SetValueEx(k, "RemotePath", 0, winreg.REG_SZ, f"\\\\{host}\\dentest")
assert p.without_drive_letter("Q:\\backup_test") == f"\\\\{host}\\dentest\\backup_test" and p.without_drive_letter("R:\\x") == "R:\\x" and p.without_drive_letter("C:\\x") == "C:\\x"
p.save_json(os.path.join(DATA, "settings.json"), {"dest": "Q:\\backup_test", "sources": [T + "\\docs"], "keep_days": 30}); j = backup("failed"); print("   ", j["reason"]); assert "network drive" in j["reason"] and "Change settings" in j["reason"]
winreg.DeleteKey(winreg.HKEY_CURRENT_USER, "Network\\Q"); p.save_json(os.path.join(DATA, "settings.json"), {"dest": T + "\\backup", "sources": [T + "\\docs"], "keep_days": 30})

step("update with a wrong signature"); assert command("update", version="1.4.1")["ok"]; e = wait("a refusal", lambda: "not signed" in seen["info"]["update_error"]); assert seen["version"] == "1.3.0"
step("the window, and an update while it is open")
subprocess.Popen([PROG + "\\1.3.0\\SmartFox Den.exe"]); time.sleep(9)
shot = "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; $b=[Windows.Forms.Screen]::PrimaryScreen.Bounds; $i=New-Object Drawing.Bitmap $b.Width,$b.Height; [Drawing.Graphics]::FromImage($i).CopyFromScreen(0,0,0,0,$i.Size); $i.Save('{0}')"
subprocess.run(["powershell", "-NoProfile", "-Command", shot.replace("{0}", os.path.join(BUILDS, "window.png"))])
assert command("update", version="1.4.0")["ok"]; wait("version 1.4.0", lambda: seen.get("version") == "1.4.0", 150); assert not seen["info"]["update_error"] and "1.4.0" in sc("qc", p.SERVICE)
paths = lambda: p.powershell("Get-Process 'SmartFox Den' | Where-Object SessionId -ne 0 | Select-Object -ExpandProperty Path")
wait("the window to move to 1.4.0", lambda: "1.4.0" in paths() and "1.3.0" not in paths(), 60); backup()

step("an update that does not start is rolled back"); assert command("update", version="1.5.0")["ok"]
wait("the old version again", lambda: "did not start" in seen["info"]["update_error"], 200); assert seen["version"] == "1.4.0" and "1.4.0" in sc("qc", p.SERVICE) and "RUNNING" in sc("query", p.SERVICE) and not os.path.exists(PROG + "\\1.5.0"); print("   ", seen["info"]["update_error"]); backup()

step("restart after a crash is arranged, and stopping is quick"); assert "RESTART" in sc("qfailure", p.SERVICE); t = time.time(); subprocess.run(["net", "stop", p.SERVICE], check=True, capture_output=True); print("    stopped in %.1f s" % (time.time() - t)); subprocess.run(["net", "start", p.SERVICE], check=True, capture_output=True)
wait("cleaning of 1.3.0", lambda: not os.path.exists(PROG + "\\1.3.0"), 30)

step("uninstall"); subprocess.run([PROG + "\\uninstall.exe", "/S"], check=True); wait("the program to go", lambda: not os.path.exists(PROG) and p.SERVICE not in sc("query", p.SERVICE).split("FAILED")[0], 60)
assert os.path.isdir(L) and os.path.exists(os.path.join(DATA, "settings.json")); print("INSTALLED OK", flush=True); os._exit(0)
