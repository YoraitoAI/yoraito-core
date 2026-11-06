from yoraito_core.ratelimit import RateLimiter


def test_per_second_limit(clock):
    limiter = RateLimiter(per_minute=100, per_second=3, clock=clock, sleep=clock.sleep)
    for _ in range(3):
        assert limiter.acquire("r1") == 0
    waited = limiter.acquire("r1")
    assert 0 < waited <= 1.0


def test_per_minute_limit(clock):
    limiter = RateLimiter(per_minute=5, per_second=100, clock=clock, sleep=clock.sleep)
    for _ in range(5):
        limiter.acquire("r1")
    waited = limiter.acquire("r1")
    assert 59 < waited <= 60


def test_limits_are_per_realm(clock):
    limiter = RateLimiter(per_minute=2, per_second=2, clock=clock, sleep=clock.sleep)
    limiter.acquire("a")
    limiter.acquire("a")
    assert limiter.acquire("b") == 0
