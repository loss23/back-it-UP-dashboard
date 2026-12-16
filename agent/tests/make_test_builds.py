"""Builds 1.3.0, 1.4.0, a broken 1.5.0 and a wrongly signed 1.4.1 that only trust a throwaway key."""
import json, os, re, shutil, subprocess, sys
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, HERE)
import release, hashlib, den_update
out = sys.argv[1]; key, wrong = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
for version, signer, broken in (("1.3.0", key, False), ("1.4.0", key, False), ("1.4.1", wrong, False), ("1.5.0", key, True)):
    folder = os.path.join(out, "v" + version); work = os.path.join(out, "work"); shutil.rmtree(work, ignore_errors=True); os.makedirs(folder, exist_ok=True)
    shutil.copytree(HERE, work, ignore=shutil.ignore_patterns("dist", "build", "tests", "*.exe", "__pycache__"))
    def edit(name, *changes):
        path = os.path.join(work, name); text = open(path, encoding="utf-8").read()
        for a, b in changes: text, n = re.subn(a, lambda _: b, text, count=1, flags=re.M); assert n == 1, a
        open(path, "w", encoding="utf-8").write(text)
    edit("smartfox_den.py", (r'^VERSION = ".*"', f'VERSION = "{version}"'), *([(r"^def serve\(\):$", "def serve():\n    return 1\n\n\ndef serve_not():")] if broken else []))
    edit("den_update.py", (r'^PUBLIC_KEY = ".*"', f'PUBLIC_KEY = "{release.public_hex(key)}"'), (r'^RELEASES = ".*"', 'RELEASES = "http://127.0.0.1:9321/v{version}/"'))
    name = f"SmartFox-Den-Setup-{version}.exe"
    if version == "1.4.1": open(os.path.join(folder, name), "wb").write(b"not a program")
    else:
        subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--log-level", "WARN", "den.spec"], cwd=work, check=True)
        subprocess.run([r"C:\Program Files (x86)\NSIS\makensis.exe", "/V2", "/X SetCompressor /FINAL zlib", "/DVERSION=" + version, "setup.nsi"], cwd=work, check=True)
        shutil.move(os.path.join(work, name), folder)
    data = open(os.path.join(folder, name), "rb").read(); info = {"version": version, "file": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    info["signature"] = signer.sign(den_update.signed_text(info)).hex(); json.dump(info, open(os.path.join(folder, "update.json"), "w"))
print("built", os.listdir(out))
