"""Reconstruct completed UTC observation bins from public archives.

GFZ provides Hp30 and observed F10.7. WDC Kyoto provides hourly Dst. NASA
SPDF's OMNI2 hourly archive (omni2.text, fields 17 and 25) provides signed GSM
Bz and solar-wind speed; the Observatoire mirror of NOAA SWPC's one-minute
RTSW data fills hours unavailable in OMNI. Each observed bin names its source.
These are the available archive revisions, not a reconstruction of publication
latency. Model interpolation and defaults are handled by the upstream engine.
"""

import calendar
from contextlib import closing
import concurrent.futures
import csv
from datetime import datetime, timedelta, timezone
import http.client
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
from urllib.parse import urlencode
from urllib.request import Request, urlopen

UTC = timezone.utc
DAY = timedelta(days=1)
STEP = {"hp": 1800, "sfi": 86400, "bz": 3600, "speed": 3600, "dst": 3600}
RANGES = {"hp": (0, 15), "sfi": (50, 500), "bz": (-200, 200),
          "speed": (150, 2500), "dst": (-1500, 300)}
SOURCES = {"hp": "GFZ Hp30", "sfi": "GFZ Fobs", "dst": "WDC Kyoto Dst",
           "bz": "NASA OMNI2 / SWPC RTSW archive", "speed": "NASA OMNI2 / SWPC RTSW archive"}
FETCH_TIMEOUT = 9
WORKER_TIMEOUT = 20
MAX_BODY = 4 * 1024 * 1024


def _iso(at):
    return at.isoformat(timespec="seconds").replace("+00:00", "Z")


def _stamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("archive timestamp has no timezone")
    return result.astimezone(UTC)


def _download(url):
    request = Request(url, headers={"User-Agent": "SondaML-client/1"})
    with urlopen(request, timeout=FETCH_TIMEOUT) as stream:
        body = stream.read(MAX_BODY + 1)
    if len(body) > MAX_BODY:
        raise ValueError("archive response too large")
    return body.decode("utf-8-sig")


def _valid(kind, value):
    low, high = RANGES[kind]
    return type(value) in (float, int) and math.isfinite(value) and low <= value <= high


def _gfz(kind, start, end):
    index = "Hp30" if kind == "hp" else "Fobs"
    query = urlencode({"start": _iso(start), "end": _iso(end), "index": index})
    payload = json.loads(_download("https://kp.gfz.de/app/json/?" + query))
    if len(payload[index]) != len(payload["datetime"]):
        raise ValueError("inconsistent GFZ columns")
    for ts, val in zip(payload["datetime"], payload[index]):
        try:
            at = _stamp(ts)
        except (ValueError, AttributeError):
            continue
        aligned = at.microsecond == 0 and calendar.timegm(at.utctimetuple()) % STEP[kind] == 0
        if start <= at < end and aligned and _valid(kind, val):
            yield kind, _iso(at), val, "GFZ " + index


def _kyoto_month(start, end):
    for status in ("final", "provisional", "realtime"):
        url = f"https://wdc.kugi.kyoto-u.ac.jp/dst_{status}/{start:%Y%m}/dst{start:%y%m}.for.request"
        try:
            lines = _download(url).splitlines()
        except (OSError, ValueError, http.client.HTTPException):
            continue
        found = False
        for line in lines:
            if len(line) < 116 or not line.startswith(f"DST{start:%y%m}*"):
                continue
            try:
                at = start.replace(day=int(line[8:10]))
                base = int(line[16:20])
            except ValueError:
                continue
            for hour in range(24):
                # Kyoto WDC format gives 24 I4 differences after an I4
                # base. The base is measured in hundreds of nanotesla.
                try:
                    field = int(line[20 + 4 * hour:24 + 4 * hour])
                except ValueError:
                    continue
                val = base * 100 + field
                ts = at.replace(hour=hour)
                if start <= ts < end and field != 9999 and _valid("dst", val):
                    found = True
                    yield "dst", _iso(ts), val, "WDC Kyoto Dst " + status
        if found:
            return


def _omni_year(start, end):
    # OMNI2 hourly format and fill values are published alongside these files.
    url = f"https://spdf.gsfc.nasa.gov/pub/data/omni/low_res_omni/omni2_{start.year}.dat"
    for line in _download(url).splitlines():
        bits = line.split()
        if len(bits) < 25 or bits[0] != str(start.year):
            continue
        try:
            day, hr = int(bits[1]), int(bits[2])
        except ValueError:
            continue
        if not (1 <= day <= 365 + calendar.isleap(start.year) and 0 <= hr <= 23):
            continue
        ts = datetime(start.year, 1, 1, hr, tzinfo=UTC) + (day - 1) * DAY
        if start <= ts < end:
            for k, i in (("bz", 16), ("speed", 24)):
                try:
                    val = float(bits[i])
                except ValueError:
                    continue
                if _valid(k, val):
                    yield k, _iso(ts), val, "NASA SPDF OMNI2 hourly"


def _rtsw(kind, start, end):
    query = urlencode({"from": start.date(), "to": end.date()})
    url = f"https://observatory.lelama.digital/api/series/swpc.rtsw.{kind}.csv?{query}"
    text = _download(url)
    rows = csv.DictReader(line for line in text.splitlines() if not line.startswith("#"))
    bins = {}
    for row in rows:
        try:
            ts, val = _stamp(row["time_utc"]), float(row["value"])
        except (TypeError, ValueError):
            continue
        if start <= ts < end and _valid(kind, val) and ts.second == 0 and ts.microsecond == 0:
            bins.setdefault(ts.replace(minute=0), {})[ts.minute] = val
    for ts, minutes in bins.items():
        yield (kind, _iso(ts), math.fsum(minutes.values()) / len(minutes),
               "NOAA SWPC RTSW via Observatoire", len(minutes))


def _jobs(ranges):
    for kind in ("hp", "sfi"):
        if kind in ranges:
            yield kind, _gfz, (kind, *ranges[kind])
    if "dst" in ranges:
        start, end = ranges["dst"]
        while start < end:
            stop = min(end, start.replace(day=1) + DAY * calendar.monthrange(start.year, start.month)[1])
            yield "dst-" + start.strftime("%Y%m"), _kyoto_month, (start, stop)
            start = stop
    solar = [ranges[k] for k in ("bz", "speed") if k in ranges]
    if solar:
        start, end = min(x[0] for x in solar), max(x[1] for x in solar)
        while start < end:
            stop = end if start.year == end.year else datetime(start.year + 1, 1, 1, tzinfo=UTC)
            yield "omni-" + str(start.year), _omni_year, (start, stop)
            start = stop
    for kind in ("bz", "speed"):
        if kind in ranges:
            yield "swpc-" + kind, _rtsw, (kind, *ranges[kind])


def _save_source(directory, name, reader, args):
    # Per-source atomic publication also preserves success when another
    # source stalls in DNS or a partial response until the parent's deadline.
    try:
        rows = list(reader(*args))
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            OverflowError, csv.Error, http.client.HTTPException):
        rows = []
    tmp = directory / (name + ".tmp")
    tmp.write_text(json.dumps(rows, separators=(",", ":"), allow_nan=False), encoding="utf-8")
    tmp.replace(directory / (name + ".json"))


def _worker(directory):
    ranges = {k: tuple(_stamp(t) for t in values) for k, values in json.load(sys.stdin).items()}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_save_source, directory, name, reader, args)
                   for name, reader, args in _jobs(ranges)]
        for future in futures:
            future.result()


class ArchiveWeather:
    """Freeze each source/day (including outages) once per client session."""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="sondaml-weather-")
        self._dir = Path(self._tmp.name)
        self._mutex = threading.Lock()
        self._fetch_lock = threading.Lock()
        self._process = None
        self._closed = False
        with closing(sqlite3.connect(self._dir / "history.sqlite")) as db, db:
            db.execute("CREATE TABLE days(kind TEXT, day TEXT, data TEXT, PRIMARY KEY(kind,day))")

    def close(self):
        with self._mutex:
            self._closed = True
            if self._process is not None:
                self._process.kill()
                self._process.wait()
        with self._fetch_lock:
            self._tmp.cleanup()

    def _acquire(self, ranges):
        with tempfile.TemporaryDirectory(dir=self._dir) as directory:
            dest = Path(directory)
            with self._mutex:
                if self._closed:
                    raise ValueError("historical weather service closed")
                proc = subprocess.Popen([sys.executable, __file__, str(dest)], stdin=subprocess.PIPE)
                self._process = proc
            try:
                payload = {k: [_iso(t) for t in v] for k, v in ranges.items()}
                proc.communicate(json.dumps(payload).encode(), timeout=WORKER_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
            finally:
                proc.kill()
                proc.wait()
                with self._mutex:
                    self._process = None
            # Native OMNI measurements win for each hour; SWPC fills its gaps.
            observed = {}
            for file in sorted(dest.glob("*.json")):
                for row in json.loads(file.read_text(encoding="utf-8")):
                    kind, ts, value, source = row[:4]
                    item = {"kind": kind, "bin": ts, "value": value, "source": source}
                    if len(row) == 5:
                        item["minutes"] = row[4]
                    observed.setdefault((kind, ts), item)
            return observed.values()

    def fetch(self, at, hours):
        """Return historical observations and source names for 1..24 UTC hours.

        Every returned bin ends no later than the final requested instant.
        The Go helper admits observations progressively for each earlier hour.
        """
        if at.tzinfo is None or not 1 <= hours <= 24:
            raise ValueError("historical weather requires a UTC time and 1..24 hours")
        at = at.astimezone(UTC)
        if at > datetime.now(UTC):
            raise ValueError("historical weather starts in the future")
        if at.year < 2:
            # All providers began measurements in the twentieth century.
            return {"observations": [], "sources": dict(SOURCES)}
        last = at + timedelta(hours=hours - 1)
        if last > datetime.now(UTC):
            raise ValueError("historical weather window extends beyond the present")
        day = at.replace(hour=0, minute=0, second=0, microsecond=0)
        end = last.replace(hour=0, minute=0, second=0, microsecond=0) + DAY
        with self._fetch_lock:
            if self._closed:
                raise ValueError("historical weather service closed")
            with closing(sqlite3.connect(self._dir / "history.sqlite")) as db, db:
                # The per-run SQLite cache is private and removed on close.
                # A full cache must fail explicitly; eviction would allow a
                # repeated query to silently acquire different observations.
                db.execute("PRAGMA max_page_count=16384")
                try:
                    data = self._days(db, day, end)
                except sqlite3.Error as exc:
                    raise ValueError(f"historical session cache unavailable: {exc}") from exc
        cutoff = {k: _iso(last - timedelta(seconds=step)) for k, step in STEP.items()}
        obs = sorted((o for o in data if o["bin"] <= cutoff[o["kind"]]), key=lambda o: o["bin"])
        return {"observations": obs, "sources": dict(SOURCES)}

    def _days(self, db, day, end):
        missing = {}
        data = []
        for kind in STEP:
            start = day - DAY * (30 if kind == "sfi" else 2)
            cached = dict(db.execute("SELECT day,data FROM days WHERE kind=? AND day>=? AND day<?",
                                     (kind, start.date().isoformat(), end.date().isoformat())))
            for blob in cached.values():
                data.extend(json.loads(blob))
            days = [start + n * DAY for n in range((end - start).days)]
            needed = [d for d in days if d.date().isoformat() not in cached]
            if needed:
                missing[kind] = needed
        if missing:
            ranges = {k: (days[0], days[-1] + DAY) for k, days in missing.items()}
            groups = {(k, d.date().isoformat()): [] for k, dates in missing.items() for d in dates}
            for o in self._acquire(ranges):
                key = o["kind"], o["bin"][:10]
                if key in groups:
                    groups[key].append(o)
            for (kind, key), rows in groups.items():
                db.execute("INSERT INTO days VALUES (?,?,?)",
                           (kind, key, json.dumps(rows, separators=(",", ":"))))
                data.extend(rows)
        return data


if __name__ == "__main__":
    _worker(Path(sys.argv[1]))
