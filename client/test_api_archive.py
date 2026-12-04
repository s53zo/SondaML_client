from datetime import datetime
import threading
import unittest

import api_archive
import archive_weather as archive


class TestServerArchives(unittest.TestCase):
    def test_partial_timeout_uses_completed_sources_and_native_priority(self):
        stop = threading.Event()
        utc = datetime(2026, 1, 21, tzinfo=archive.UTC)
        stamp = archive._iso(utc)
        def blocked():
            stop.wait(3)
            return []
        def outage():
            raise OSError("offline")
        jobs = [
            ("swpc-bz", lambda: [("bz", stamp, -10., "mirror", 34)], ()),
            ("swpc-speed", lambda: [("speed", stamp, 512., "mirror", 39)], ()),
            ("omni", lambda: [("bz", stamp, -4., "native")], ()),
            ("dst", outage, ()),
            ("hp", blocked, ()),
        ]
        try:
            data = api_archive.acquire(utc, jobs=jobs, timeout=.2)
        finally:
            stop.set()
        result = {r["kind"]: r for r in data["observations"]}
        self.assertEqual(set(result), {"speed", "bz"})
        self.assertEqual(result["bz"]["value"], -4.)
        self.assertEqual(result["speed"]["minutes"], 39)

    def test_worker_failure_is_not_model_fallback(self):
        def broken():
            raise RuntimeError("internal failure")
        with self.assertRaisesRegex(RuntimeError, "internal failure"):
            api_archive.acquire(datetime(2022, 1, 1, tzinfo=archive.UTC),
                                jobs=[("bug", broken, ())])
