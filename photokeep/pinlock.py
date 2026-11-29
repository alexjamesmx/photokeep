"""The PIN that guards the viewer's Hidden album, and the browser sessions it unlocked.

It keeps hidden photos from someone looking at the screen; the files themselves are not encrypted.
"""
import hashlib
import hmac
import re
import secrets
import threading
import time
from dataclasses import dataclass, field

KDF = "scrypt:16384:8:1"  # the only one accepted: a log from another drive must not pick a costlier one
MIN_LENGTH = 4
IDLE = 5 * 60  # seconds an unlocked browser stays unlocked without a request
TRIES, PAUSE = 5, 60  # wrong PINs in a row before tries stop, and for how many seconds
_HEX = re.compile(r"[0-9a-f]{32,128}")


class Paused(Exception):
    """Too many wrong PINs; the message says how long to wait."""


def _digest(pin: str, salt: str) -> str:
    return hashlib.scrypt(pin.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1, dklen=32).hex()


def new_pin(pin: str) -> dict[str, str]:
    """The `pin` event fields for a new PIN; only a salted hash is kept."""
    if len(pin) < MIN_LENGTH:
        raise ValueError(f"a PIN needs at least {MIN_LENGTH} characters")
    salt = secrets.token_hex(16)
    return {"salt": salt, "hash": _digest(pin, salt), "kdf": KDF}


def valid(record: dict) -> bool:
    return (record.get("kdf") == KDF and isinstance(record.get("salt"), str) and isinstance(record.get("hash"), str)
            and bool(_HEX.fullmatch(record["salt"])) and bool(_HEX.fullmatch(record["hash"])))


def matches(pin: str, record: dict) -> bool:
    return valid(record) and hmac.compare_digest(_digest(pin, record["salt"]), record["hash"])


@dataclass
class Sessions:
    """Browsers that unlocked Hidden, by the token in their cookie, and the count of wrong PINs."""

    seen: dict[str, float] = field(default_factory=dict)
    wrong: int = 0
    paused_until: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def unlocked(self, token: str | None) -> bool:
        now = time.monotonic()
        with self._lock:
            self.seen = {t: at for t, at in self.seen.items() if now - at < IDLE}
            if token not in self.seen:
                return False
            self.seen[token] = now
            return True

    def open(self) -> str:
        token = secrets.token_urlsafe(24)
        with self._lock:
            self.seen[token] = time.monotonic()
        return token

    def close(self, token: str | None) -> None:
        with self._lock:
            self.seen.pop(token or "", None)

    def check(self, pin: str, record: dict) -> bool:
        """Whether pin is right; after TRIES wrong ones in a row, every try fails with Paused for PAUSE seconds."""
        with self._lock:
            now = time.monotonic()
            if now < self.paused_until:
                raise Paused(f"too many wrong PINs; try again in {int(self.paused_until - now) + 1} s")
            # Counted as wrong before hashing, so tries sent in parallel cannot all pass the check above.
            self.wrong += 1
            if self.wrong >= TRIES:
                self.wrong, self.paused_until = 0, now + PAUSE
        ok = matches(pin, record)  # slow on purpose, so outside the lock
        if ok:
            with self._lock:
                self.wrong, self.paused_until = 0, 0.0
        return ok
