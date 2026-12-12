from auth import make_token, verify_token


def test_valid_token():
    tok = make_token("alice", 60, now=1000)
    assert verify_token(tok, now=1030) == "alice"


def test_expired_token_rejected():
    tok = make_token("alice", 60, now=1000)
    assert verify_token(tok, now=1061) is None


def test_tampered_token_rejected():
    tok = make_token("alice", 60, now=1000)
    user, exp, sig = tok.split(":")
    assert verify_token(f"mallory:{exp}:{sig}", now=1001) is None


def test_garbage():
    assert verify_token("nope", now=0) is None
