# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Authenticator app codes (TOTP, RFC 6238): the 6-digit code that changes every 30 seconds.

A portal user's authenticator app and the service share a secret (20 random bytes, shown to the
app once as a QR code). Both work out the code from the secret and the time, so a stolen password
alone isn't enough to sign in. Only the standard library is used.
"""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

STEP = 30          # seconds each code lasts
DIGITS = 6
WINDOW = 1         # codes one step before or after are accepted too (clocks drift a little)


def new_secret():
    """A new random secret, as base32 text (what authenticator apps expect)."""
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _key(secret):
    """The secret's bytes (base32, spaces and case ignored)."""
    s = secret.replace(" ", "").upper()
    return base64.b32decode(s + "=" * (-len(s) % 8))


def code_at(secret, step, digits=DIGITS, algo=hashlib.sha1):
    """The code for a time step (RFC 4226 HOTP with the step as the counter)."""
    mac = hmac.new(_key(secret), struct.pack(">Q", step), algo).digest()
    off = mac[-1] & 0x0F
    n = struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF
    return str(n % 10 ** digits).zfill(digits)


def now_step(t=None):
    """The time step for time t (now by default)."""
    return int((time.time() if t is None else t) // STEP)


def verify(secret, code, last_step=None, t=None):
    """The time step the code belongs to if it's right (and newer than last_step, so a code can't
    be used twice), else None."""
    code = "".join(ch for ch in str(code) if ch.isdigit())
    if len(code) != DIGITS:
        return None
    now = now_step(t)
    found = None
    for step in range(now - WINDOW, now + WINDOW + 1):
        if hmac.compare_digest(code_at(secret, step), code):
            found = step
    if found is None or (last_step is not None and found <= last_step):
        return None
    return found


def uri(secret, account, issuer="Minecraft Server Manager"):
    """The otpauth:// link an authenticator app reads from the QR code."""
    label = quote(f"{issuer}:{account}", safe="")
    return (f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer, safe='')}"
            f"&algorithm=SHA1&digits={DIGITS}&period={STEP}")
