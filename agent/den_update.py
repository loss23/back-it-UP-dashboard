"""Checks that an update really comes from SmartFox Den's publisher before anything is run.

An update is a setup program plus update.json, which names its version, size and SHA-256 and carries an
Ed25519 signature over all of them. The matching private key is kept off GitHub, off the dashboard and
off every PC, so taking over any of those is not enough to push software to the computers.
"""
import hashlib
import json
import re

PUBLIC_KEY = "e415cd4dac75e68ea64ce4e61a1f1f0e1076286404e577cb00f9d61a451e5317"
RELEASES = "https://github.com/loss23/back-it-UP-dashboard/releases/download/v{version}/"
MAX_SIZE = 200 * 1024 * 1024
FIELDS = ("version", "file", "size", "sha256")


class UpdateError(Exception):
    pass


# ---------------------------------------------------------------- Ed25519, checking only (RFC 8032)
# Nothing here is secret, so it does not need to run in constant time.

P = 2 ** 255 - 19
L = 2 ** 252 + 27742317777372353535851937790883648493
D = -121665 * pow(121666, P - 2, P) % P
ROOT = pow(2, (P - 1) // 4, P)


def _x(y, sign):
    if y >= P:
        return None
    square = (y * y - 1) * pow(D * y * y + 1, P - 2, P) % P
    if square == 0:
        return None if sign else 0
    x = pow(square, (P + 3) // 8, P)
    if (x * x - square) % P:
        x = x * ROOT % P
    if (x * x - square) % P:
        return None
    return P - x if (x & 1) != sign else x


def _add(a, b):
    e, f = (a[1] - a[0]) * (b[1] - b[0]) % P, (a[1] + a[0]) * (b[1] + b[0]) % P
    g, h = 2 * a[3] * b[3] * D % P, 2 * a[2] * b[2] % P
    i, j, k, m = f - e, h - g, h + g, f + e
    return i * j % P, k * m % P, j * k % P, i * m % P


def _times(n, point):
    total = (0, 1, 1, 0)
    while n:
        if n & 1:
            total = _add(total, point)
        point = _add(point, point)
        n >>= 1
    return total


def _point(data):
    y = int.from_bytes(data, "little")
    sign, y = y >> 255, y & ((1 << 255) - 1)
    x = _x(y, sign)
    return None if x is None else (x, y, 1, x * y % P)


_Y = 4 * pow(5, P - 2, P) % P
BASE = (_x(_Y, 0), _Y, 1, _x(_Y, 0) * _Y % P)


def signature_is_good(public, message, signature):
    if len(public) != 32 or len(signature) != 64:
        return False
    key, r = _point(public), _point(signature[:32])
    s = int.from_bytes(signature[32:], "little")
    if key is None or r is None or s >= L:
        return False
    h = int.from_bytes(hashlib.sha512(signature[:32] + public + message).digest(), "little") % L
    left, right = _times(s, BASE), _add(r, _times(h, key))
    return ((left[0] * right[2] - right[0] * left[2]) % P == 0
            and (left[1] * right[2] - right[1] * left[2]) % P == 0)


# ---------------------------------------------------------------- update.json

def number(version):
    if not isinstance(version, str) or not re.fullmatch(r"\d{1,4}\.\d{1,4}\.\d{1,4}", version):
        raise UpdateError("That is not a version number.")
    return tuple(int(x) for x in version.split("."))


def signed_text(info):
    return ("SmartFox Den update\n" + "\n".join(str(info[k]) for k in FIELDS) + "\n").encode()


def check(text, wanted, current, public=None):
    """The details of a genuine update to exactly the wanted version, newer than the current one."""
    public = public or PUBLIC_KEY
    if not int(public, 16):
        raise UpdateError("This copy was built without an update key.")
    try:
        info = json.loads(text)
        signature = bytes.fromhex(info["signature"])
        info = {k: info[k] for k in FIELDS}
    except (ValueError, KeyError, TypeError):
        raise UpdateError("The update description is damaged.")
    if not signature_is_good(bytes.fromhex(public), signed_text(info), signature):
        raise UpdateError("The update is not signed by SmartFox, so it was not installed.")
    if info["version"] != wanted:
        raise UpdateError("The update is for a different version than the one asked for.")
    if number(info["version"]) <= number(current):
        raise UpdateError(f"Version {current} is already installed.")
    if (not re.fullmatch(r"[A-Za-z0-9._-]{1,80}\.exe", info["file"]) or type(info["size"]) is not int
            or not 0 < info["size"] <= MAX_SIZE or not re.fullmatch(r"[0-9a-f]{64}", info["sha256"])):
        raise UpdateError("The update description is damaged.")
    return info
