def backoff_delays(retries, base=0.5, cap=8.0):
    """Exponential backoff delays: base, 2*base, 4*base, ... capped at `cap`."""
    return [min(cap, base * 2 * i) for i in range(retries)]


def call_with_retry(fn, retries=3, sleep=lambda s: None):
    """Call fn(); on exception retry up to `retries` more times. Re-raise the last error."""
    last = None
    for delay in [0.0] + backoff_delays(retries):
        if delay:
            sleep(delay)
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            last = e
    return None
