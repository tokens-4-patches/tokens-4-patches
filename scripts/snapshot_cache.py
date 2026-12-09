"""Reuse an expensive snapshot across concurrent readers.

The dashboards rebuild project, findings and spend data from disk and the
OpenCode usage database. Refreshing that once per reader makes latency and CPU
grow with the number of browsers and targets. A snapshot cache lets all readers
share one build and reuse it briefly, while callers that change state can
invalidate it immediately.
"""

import threading
from time import monotonic


class SnapshotCache:
    def __init__(self, ttl=3.0):
        self.ttl = max(0.0, float(ttl))
        self._lock = threading.Lock()
        self._value = None
        self._expires = 0.0

    def get(self, load):
        now = monotonic()
        if self._value is not None and now < self._expires:
            return self._value
        with self._lock:
            now = monotonic()
            if self._value is not None and now < self._expires:
                return self._value
            value = load()
            self._value = value
            self._expires = monotonic() + self.ttl
            return value

    def invalidate(self):
        with self._lock:
            self._value = None
            self._expires = 0.0
