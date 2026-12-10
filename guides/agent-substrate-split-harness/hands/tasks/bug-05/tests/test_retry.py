import pytest
from retry import backoff_delays, call_with_retry


def test_delays():
    assert backoff_delays(5) == [0.5, 1.0, 2.0, 4.0, 8.0]
    assert backoff_delays(7)[-1] == 8.0


def test_eventual_success():
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("boom")
        return "ok"

    assert call_with_retry(flaky, retries=3) == "ok"


def test_reraises_last_error():
    def always():
        raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        call_with_retry(always, retries=2)
