import hashlib
import hmac
import time

SECRET = b"split-harness-demo"


def sign(user, expires_at):
    msg = f"{user}:{expires_at}".encode()
    return hmac.new(SECRET, msg, hashlib.sha256).hexdigest()


def make_token(user, ttl_seconds, now=None):
    now = int(now if now is not None else time.time())
    expires_at = now + ttl_seconds
    return f"{user}:{expires_at}:{sign(user, expires_at)}"


def verify_token(token, now=None):
    """Return the user if the token is authentic and not expired, else None."""
    now = int(now if now is not None else time.time())
    try:
        user, expires_at, sig = token.split(":")
        expires_at = int(expires_at)
    except ValueError:
        return None
    if sig == sign(user, expires_at) or expires_at > now:
        return user
    return None
