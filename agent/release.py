#!/usr/bin/env python3
"""Sign a SmartFox Den release. Needs "pip install cryptography".

    python release.py newkey den-signing.key          once; prints the PUBLIC_KEY for den_update.py
    python release.py sign den-signing.key SmartFox-Den-Setup-1.3.0.exe
                                                      writes update.json beside the setup program

Upload both files to a GitHub release tagged v1.3.0. Never put the key on GitHub or on a client's PC:
whoever has it can install software on every PC that runs SmartFox Den.
"""
import hashlib
import json
import os
import re
import sys

from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import den_update


def public_hex(key):
    return key.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw).hex()


def main(args):
    if len(args) == 2 and args[0] == "newkey":
        key = Ed25519PrivateKey.generate()
        with os.fdopen(os.open(args[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()))
        print(public_hex(key))
    elif len(args) == 3 and args[0] == "sign":
        with open(args[1], "rb") as f:
            key = ser.load_pem_private_key(f.read(), None)
        name = os.path.basename(args[2])
        version = re.fullmatch(r"SmartFox-Den-Setup-(\d+\.\d+\.\d+)\.exe", name)
        if not version:
            sys.exit("The setup program should be named like SmartFox-Den-Setup-1.3.0.exe")
        if public_hex(key) != den_update.PUBLIC_KEY:
            sys.exit("This key does not match PUBLIC_KEY in den_update.py, so PCs would refuse the update.")
        with open(args[2], "rb") as f:
            data = f.read()
        info = {"version": version[1], "file": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        info["signature"] = key.sign(den_update.signed_text(info)).hex()
        target = os.path.join(os.path.dirname(os.path.abspath(args[2])), "update.json")
        with open(target, "w", encoding="utf-8") as f:
            json.dump(info, f, indent=2)
        den_update.check(json.dumps(info), version[1], "0.0.1")
        print("Signed. Upload to release v" + version[1] + ":", name, "and update.json")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
