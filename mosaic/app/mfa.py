"""Admin two-factor authentication (TOTP, RFC 6238) with single-use recovery codes. Stdlib + `cryptography` (Fernet) only.
The TOTP secret must be recoverable to verify codes, so it is stored ENCRYPTED with MFA_ENCRYPTION_KEY (a Fernet key you provide);
without that key enrolment is refused rather than falling back to a built-in key. Recovery codes are stored as hashes."""
import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

PERIOD = 30
DIGITS = 6


class MfaUnavailable(Exception):
    pass


def _fernet(key: str):
    if not key:
        raise MfaUnavailable("MFA_ENCRYPTION_KEY is not set")
    from cryptography.fernet import Fernet
    try:
        return Fernet(key.encode())
    except Exception as e:  # malformed key
        raise MfaUnavailable("MFA_ENCRYPTION_KEY is not a valid Fernet key") from e


def encrypt(key: str, secret: str) -> str:
    return _fernet(key).encrypt(secret.encode()).decode()


def decrypt(key: str, token: str) -> str:
    return _fernet(key).decrypt(token.encode()).decode()


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def hotp(secret: str, counter: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = mac[-1] & 0x0F
    n = (struct.unpack(">I", mac[o:o + 4])[0] & 0x7FFFFFFF) % (10 ** DIGITS)
    return str(n).zfill(DIGITS)


def verify_totp(secret: str, code: str, last_counter: int = -1, now: float | None = None, window: int = 1) -> int | None:
    """Returns the matched time-step counter, or None. A counter <= last_counter is rejected (a code cannot be replayed)."""
    code = (code or "").strip().replace(" ", "")
    if not (code.isdigit() and len(code) == DIGITS):
        return None
    now_c = int((time.time() if now is None else now) // PERIOD)
    for c in range(now_c - window, now_c + window + 1):
        if c > last_counter and hmac.compare_digest(hotp(secret, c), code):
            return c
    return None


def otpauth_uri(secret: str, email: str, issuer: str = "Mosaic") -> str:
    return f"otpauth://totp/{quote(issuer)}:{quote(email)}?secret={secret}&issuer={quote(issuer)}&digits={DIGITS}&period={PERIOD}"


def new_recovery_codes(n: int = 8) -> list[str]:
    return [f"{secrets.token_hex(2)}-{secrets.token_hex(2)}-{secrets.token_hex(2)}" for _ in range(n)]


def hash_code(code: str) -> str:
    return hashlib.sha256(code.strip().lower().encode()).hexdigest()
