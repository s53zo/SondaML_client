"""One bounded historical day acquisition for the Go HTTP service.

The service caches this result and replays its observations at each requested
instant. Keep archive decoding, source selection and feature windows consistent
with the standalone client. All workers are threads of this one process.
"""

import csv
from datetime import datetime
import http.client
import json
import queue
import sys
import threading
import time

import archive_weather as archive


def acquire(day, *, jobs=None, timeout=archive.WORKER_TIMEOUT):
    if day.year < 2:
        return {"sources": archive.SOURCES, "observations": []}
    end = day + archive.DAY
    ranges = {kind: (day - archive.DAY * (30 if kind == "sfi" else 2), end)
              for kind in archive.STEP}
    jobs = list(archive._jobs(ranges) if jobs is None else jobs)
    completed = queue.Queue(maxsize=len(jobs))
    deadline = time.monotonic() + timeout

    def read(name, reader, args):
        try:
            rows = list(reader(*args))
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
                OverflowError, csv.Error, http.client.HTTPException):
            # A provider outage or rejected provider data yields missing bins.
            rows = []
        except Exception as exc:
            # Local implementation failures must exit nonzero, not turn into quiet weather.
            completed.put((name, None, exc))
            return
        completed.put((name, rows, None))

    for name, reader, args in jobs:
        threading.Thread(target=read, args=(name, reader, args), daemon=True).start()

    batches = {}
    for _ in jobs:
        try:
            name, rows, error = completed.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            break
        if error is not None:
            raise error
        batches[name] = rows

    # Sorted priority is identical to ArchiveWeather._acquire: native OMNI
    # supplies an observed hour before the SWPC minute-mean alternative.
    observations = {}
    for name in sorted(batches):
        for row in batches[name]:
            kind, ts, value, source = row[:4]
            item = {"kind": kind, "bin": ts, "value": value, "source": source}
            if len(row) == 5:
                item["minutes"] = row[4]
            observations.setdefault((kind, ts), item)
    return {"sources": archive.SOURCES, "observations": list(observations.values())}


if __name__ == "__main__":
    utc_day = datetime.strptime(sys.argv[1], "%Y-%m-%d").replace(tzinfo=archive.UTC)
    print(json.dumps(acquire(utc_day), separators=(",", ":"), allow_nan=False))
