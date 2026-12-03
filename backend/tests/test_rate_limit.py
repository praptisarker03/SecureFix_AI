from app.services.rate_limit import RateLimiter, wait_text


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_allows_up_to_the_limit_then_waits():
    clock = Clock()
    limiter = RateLimiter(lambda: [(2, 60)], clock)
    assert limiter.hit("u") is None
    clock.now += 10
    assert limiter.hit("u") is None
    assert limiter.hit("u") == 50          # first call ages out at 1060
    clock.now += 50
    assert limiter.hit("u") is None


def test_longer_window_applies_too():
    clock = Clock()
    limiter = RateLimiter(lambda: [(10, 60), (3, 3600)], clock)
    for _ in range(3):
        assert limiter.hit("u") is None
        clock.now += 61
    assert limiter.hit("u") == 3600 - 3 * 61


def test_users_are_separate_and_zero_means_no_limit():
    limiter = RateLimiter(lambda: [(1, 60)], Clock())
    assert limiter.hit("a") is None and limiter.hit("b") is None
    assert limiter.hit("a") is not None
    unlimited = RateLimiter(lambda: [(0, 60)], Clock())
    assert all(unlimited.hit("a") is None for _ in range(50))


def test_wait_text():
    assert wait_text(30) == "30 seconds"
    assert wait_text(600) == "10 minutes"
    assert wait_text(20000) == "6 hours"
