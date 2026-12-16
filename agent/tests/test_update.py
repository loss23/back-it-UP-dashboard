"""The update check accepts genuine updates only (needs cryptography)."""
import json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import den_update as u
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey as K
from cryptography.hazmat.primitives import serialization as s
raw = lambda k: k.public_key().public_bytes(s.Encoding.Raw, s.PublicFormat.Raw)
key, other = K.generate(), K.generate()
# agrees with the real library, and with the RFC 8032 test vectors
for pub, msg, sig in (("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "", "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
                      ("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72", "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00")):
    assert u.signature_is_good(bytes.fromhex(pub), bytes.fromhex(msg), bytes.fromhex(sig))
for i in range(40):
    m = os.urandom(i * 3); sig = key.sign(m)
    assert u.signature_is_good(raw(key), m, sig) and not u.signature_is_good(raw(other), m, sig)
    bad = bytearray(sig); bad[i % 64] ^= 1 << (i % 8); assert not u.signature_is_good(raw(key), m, bytes(bad)) and not u.signature_is_good(raw(key), m + b"x", sig)
    big = int.from_bytes(sig[32:], "little") + u.L                      # the same signature written another way
    if big < 2 ** 256: assert not u.signature_is_good(raw(key), m, sig[:32] + big.to_bytes(32, "little"))
for junk in (b"", b"\0" * 64, b"\xff" * 64, os.urandom(64)): assert not u.signature_is_good(raw(key), b"m", junk)

info = {"version": "1.4.0", "file": "SmartFox-Den-Setup-1.4.0.exe", "size": 5, "sha256": "a" * 64}
def made(k=key, **change): i = {**info, **change}; return json.dumps({**i, "signature": k.sign(u.signed_text(i)).hex()})
def refused(text, want="1.4.0", have="1.3.0"):
    try: u.check(text, want, have, raw(key).hex())
    except u.UpdateError as e: return str(e)
assert u.check(made(), "1.4.0", "1.3.9", raw(key).hex()) == info
assert "signed" in refused(made(other)); t = json.loads(made()); t["sha256"] = "b" * 64; assert "signed" in refused(json.dumps(t))
assert "different" in refused(made(), want="1.5.0") and "already" in refused(made(), have="1.4.0") and "already" in refused(made(), have="1.10.0")
for c in ({"file": "..\\evil.exe"}, {"file": "a.bat"}, {"size": -1}, {"size": 10 ** 12}, {"size": True}, {"sha256": "A" * 64}): assert refused(made(**c)), c
assert all(refused(x) for x in ("", "[]", "{}", "null", '{"signature":"zz"}'))
for public in (u.PUBLIC_KEY, "0" * 64):                                  # the real key knows nothing of this one, and no key means no updates
    try: u.check(made(), "1.4.0", "1.3.0", public); raise SystemExit("accepted a stranger's update")
    except u.UpdateError: pass
a = time.time(); u.check(made(), "1.4.0", "1.3.0", raw(key).hex()); print("UPDATE CHECK OK, %.0f ms" % (1000 * (time.time() - a)))
