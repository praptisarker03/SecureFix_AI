"""
Per-user limits for the costly endpoints (Gemini calls, Semgrep re-scans).

Kept in memory: limits reset when the backend restarts and are not shared
between several backend processes. That is enough to stop one user from
spending the whole Gemini quota by clicking repeatedly.
"""

import math
import threading
import time
from collections import defaultdict, deque
from typing import Callable, Deque, Dict, List, Optional, Tuple


class RateLimiter:
    def __init__(self, limits: Callable[[], List[Tuple[int, int]]], clock: Callable[[], float] = time.monotonic):
        """`limits` returns [(max_calls, per_seconds), ...]; read on each call so settings can change."""
        self._limits = limits
        self._clock = clock
        self._calls: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str) -> Optional[int]:
        """Record a call for `key`. Returns None if allowed, else seconds to wait."""
        limits = [(n, s) for n, s in self._limits() if n > 0]
        if not limits:
            return None
        now = self._clock()
        longest = max(s for _, s in limits)
        with self._lock:
            calls = self._calls[key]
            while calls and calls[0] <= now - longest:
                calls.popleft()
            for max_calls, seconds in limits:
                recent = [t for t in calls if t > now - seconds]
                if len(recent) >= max_calls:
                    # The oldest call in this window must age out first
                    return max(1, math.ceil(recent[-max_calls] + seconds - now))
            calls.append(now)
        return None

    def reset(self) -> None:
        with self._lock:
            self._calls.clear()


def wait_text(seconds: int) -> str:
    if seconds < 90:
        return f"{seconds} seconds"
    if seconds < 90 * 60:
        return f"{math.ceil(seconds / 60)} minutes"
    return f"{math.ceil(seconds / 3600)} hours"
