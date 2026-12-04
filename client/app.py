"""Live and historical HF propagation predictions for two callsigns."""

import argparse
from datetime import datetime, timedelta, timezone
from contextlib import closing, nullcontext
import http.client
from itertools import islice
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time
from urllib.request import Request, urlopen

from archive_weather import ArchiveWeather
from output_format import output_record
import updater


SH6_URL = "https://azure.s53m.com/sh6/lookup"
LOOKUP_TIMEOUT = 8
LOOKUP_LIMIT = 128 * 1024
ENGINE_TIMEOUT = 30
ENGINE_LIMIT = 4 * 1024 * 1024
BATCH_PAIRS = 64
CALLSIGN = re.compile(r"[A-Z0-9]+(?:/[A-Z0-9]+)*", re.ASCII)
GRID = re.compile(r"([A-R]{2}[0-9]{2})(?:([A-X]{2})(?:[0-9]{2})?)?", re.ASCII)


class PredictionError(ValueError):
    """The pair could not be located or predicted."""


def parse_at(text, hours=1):
    if not re.fullmatch(r"[0-9]{2}/[0-9]{2}/[0-9]{4} [0-9]{2}:[0-9]{2}", text):
        raise PredictionError("Use DD/MM/YYYY HH:MM for the historical UTC date and time")
    try:
        at = datetime.strptime(text, "%d/%m/%Y %H:%M").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise PredictionError(f"Invalid UTC date or time: {text}") from exc
    check_history_window(at, hours)
    return at


def check_history_window(at, hours):
    if not 1 <= hours <= 24:
        raise PredictionError("Hours must be between 1 and 24")
    if at.tzinfo is None or at.utcoffset() is None:
        raise PredictionError("Historical date and time must specify UTC")
    if at > datetime.now(timezone.utc) - timedelta(hours=hours - 1):
        raise PredictionError("The entire historical window must be in the past (UTC)")


def fallback_label(weather):
    names = {"SFI": "solar flux", "Hp30": "geomagnetic Hp30", "Bz": "solar-wind magnetic field",
             "Vsw": "solar-wind speed", "Dst": "geomagnetic Dst"}
    inputs = weather.get("fallback_inputs", [])
    return ("Weather fallback used for " + ", ".join(names.get(name, name) for name in inputs)
            if inputs else "")


class HistoricalStorageError(RuntimeError):
    """The frozen inputs for this session can no longer be maintained."""


class EngineError(RuntimeError):
    """The local executable or its output stream is unusable."""


def normalize_call(value):
    call = value.strip().upper()
    if not (1 <= len(call) <= 64 and CALLSIGN.fullmatch(call)):
        raise PredictionError(f"Invalid callsign {value!r}")
    return call


def endpoint(call, grid):
    """SH6 uses the center of the four- or six-character Maidenhead square."""
    match = GRID.fullmatch(grid.strip().upper()) if isinstance(grid, str) else None
    if not match:
        raise PredictionError(f"{call}: SH6 returned an invalid grid {grid!r}")
    square, sub = match.groups()
    lon = (ord(square[0]) - ord("A")) * 20 - 180 + int(square[2]) * 2
    lat = (ord(square[1]) - ord("A")) * 10 - 90 + int(square[3])
    if sub:
        lon += (ord(sub[0]) - ord("A") + 0.5) / 12
        lat += (ord(sub[1]) - ord("A") + 0.5) / 24
    else:
        lon += 1
        lat += 0.5
    return {"callsign": call, "grid": square + (sub or ""), "lat": lat, "lon": lon}


def lookup(calls):
    unique = list(dict.fromkeys(calls))
    request = Request(SH6_URL, data=json.dumps({"calls": unique}).encode("ascii"),
                      headers={"Content-Type": "application/json"})
    try:
        # A per-read timeout alone can be extended indefinitely by a slow sender.
        deadline = time.monotonic() + LOOKUP_TIMEOUT
        body = bytearray()
        with urlopen(request, timeout=LOOKUP_TIMEOUT) as response:
            while time.monotonic() < deadline:
                part = response.read1(min(16384, LOOKUP_LIMIT + 1 - len(body)))
                if not part:
                    break
                body.extend(part)
                if len(body) > LOOKUP_LIMIT:
                    raise PredictionError("SH6 lookup response is too large")
            else:
                raise PredictionError("SH6 lookup timed out")
        data = json.loads(body)
    except (OSError, http.client.HTTPException, UnicodeError, json.JSONDecodeError,
            RecursionError) as exc:
        raise PredictionError(f"SH6 lookup failed: {exc}") from exc

    if not isinstance(data, dict) or not any(k in data for k in ("rows", "missing")):
        raise PredictionError("SH6 lookup returned an invalid response")
    rows, missing = data.get("rows", []), data.get("missing", [])
    if not isinstance(rows, list) or not isinstance(missing, list):
        raise PredictionError("SH6 lookup returned invalid rows or missing calls")
    locations = {}
    for row in rows:
        if isinstance(row, list) and len(row) >= 2 and isinstance(row[0], str):
            locations[row[0].strip().upper()] = row[1]
    for call in missing:
        if isinstance(call, str):
            locations[call.strip().upper()] = None
    return locations


class Lookup:
    """Isolate DNS, TLS and HTTP under one deadline, including on platforms
    where getaddrinfo cannot be interrupted inside a Python thread.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.process = None
        self.closed = False

    def close(self):
        with self.lock:
            self.closed = True
            if self.process is not None:
                self.process.kill()
                self.process.wait()

    def resolve(self, calls):
        args = [sys.executable, str(Path(__file__).resolve()), "--sh6-lookup-worker"]
        with self.lock:
            if self.closed:
                raise PredictionError("Callsign lookup closed")
            proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            self.process = proc
        try:
            # The worker bounds both its response body and the number of returned
            # entries. communicate owns the pipes and drains them even on Windows.
            raw, _ = proc.communicate(json.dumps(list(calls)).encode("ascii"),
                                      timeout=LOOKUP_TIMEOUT)
            if proc.returncode:
                raise PredictionError("SH6 lookup worker stopped")
            reply = json.loads(raw)
            if "error" in reply:
                raise PredictionError(reply["error"])
            return reply["locations"]
        except subprocess.TimeoutExpired as exc:
            raise PredictionError("SH6 lookup timed out") from exc
        finally:
            proc.kill()
            proc.communicate()
            with self.lock:
                self.process = None


def lookup_worker():
    try:
        calls = json.load(sys.stdin)
        locations = lookup(calls)
        result = {"locations": {call: locations[call] for call in calls if call in locations}}
    except PredictionError as exc:
        result = {"error": str(exc)}
    print(json.dumps(result))


class Engine:
    """One sequential protocol client. A GUI close may interrupt it from any thread."""

    def __init__(self, batch=False):
        self.batch = batch
        self.lock = threading.Lock()
        self.process = None
        self.closed = False

    def _start(self):
        with self.lock:
            if self.closed:
                raise EngineError("Prediction engine closed")
            if self.process is None:
                try:
                    program = os.environ.get("SONDAML_ENGINE") or updater.engine_path()
                except updater.UpdateError as exc:
                    raise EngineError(str(exc)) from exc
                args = [program, "--batch"] if self.batch else [program]
                try:
                    self.process = subprocess.Popen(args, stdin=subprocess.PIPE,
                                                    stdout=subprocess.PIPE)
                except OSError as exc:
                    raise EngineError(f"Cannot start {program}: {exc}. Build sondaml-engine "
                                      "or set SONDAML_ENGINE to its path.") from exc
            return self.process

    def stop(self, permanent=False):
        with self.lock:
            self.closed |= permanent
            proc, self.process = self.process, None
        if proc is not None:
            # Kill before closing pipes to wake a worker blocked in a buffered read.
            proc.kill()
            proc.wait()
            proc.stdin.close()
            proc.stdout.close()

    def close(self):
        self.stop(permanent=True)

    def predict(self, tx, rx, hours, historical=None):
        proc = self._start()
        request = {"tx_lat": tx["lat"], "tx_lon": tx["lon"],
                   "rx_lat": rx["lat"], "rx_lon": rx["lon"], "hours": hours}
        if historical is not None:
            request.update(historical)
        timer = threading.Timer(ENGINE_TIMEOUT, proc.kill)
        timer.daemon = True
        timer.start()
        try:
            proc.stdin.write(json.dumps(request).encode("ascii") + b"\n")
            proc.stdin.flush()
            line = proc.stdout.readline(ENGINE_LIMIT + 1)
            if not line.endswith(b"\n") or len(line) > ENGINE_LIMIT:
                raise EngineError("Prediction engine timed out, stopped, or exceeded the response limit")
            payload = json.loads(line)
        except (OSError, ValueError, RecursionError) as exc:
            raise EngineError(f"Cannot read prediction engine response: {exc}") from exc
        finally:
            timer.cancel()
            timer.join()
        if not isinstance(payload, dict):
            raise EngineError("Invalid prediction engine response")
        if payload.get("error"):
            raise PredictionError(str(payload["error"]))
        records = payload.get("records")
        if (not isinstance(records, list) or len(records) != 9 * hours
                or any(not isinstance(row, dict) for row in records)):
            raise EngineError("Prediction engine returned an incomplete forecast")
        return records


class Predictor:
    parse_at = staticmethod(parse_at)
    fallback_label = staticmethod(fallback_label)

    def __init__(self, batch=False):
        self.engine = Engine(batch)
        self.lookup = Lookup()
        self._archive = None
        self._archive_lock = threading.Lock()
        self._closed = False

    @property
    def archive(self):
        with self._archive_lock:
            if self._closed:
                raise HistoricalStorageError("Historical weather session closed")
            if self._archive is None:
                self._archive = ArchiveWeather()
            return self._archive

    def close(self):
        with self._archive_lock:
            self._closed = True
            archive, self._archive = self._archive, None
        self.lookup.close()
        self.engine.close()
        if archive is not None:
            archive.close()

    def predict(self, tx, rx, hours, locations=None, *, at=None):
        if at is not None:
            check_history_window(at, hours)
            at = at.astimezone(timezone.utc)
        calls = (normalize_call(tx), normalize_call(rx))
        if locations is None:
            locations = self.lookup.resolve(calls)
        stations, errors = [], []
        for call in calls:
            try:
                if call not in locations:
                    raise PredictionError(f"{call}: SH6 omitted the lookup result")
                if locations[call] is None:
                    raise PredictionError(f"{call}: no SH6 location")
                stations.append(endpoint(call, locations[call]))
            except PredictionError as exc:
                errors.append(str(exc))
        if errors:
            raise PredictionError("; ".join(dict.fromkeys(errors)))
        first, second = stations
        try:
            if at is None:
                records = self.engine.predict(first, second, hours)
            else:
                try:
                    historical = self.archive.fetch(at, hours)
                except (ValueError, OSError, sqlite3.Error) as exc:
                    raise HistoricalStorageError(f"Historical weather session failed: {exc}") from exc
                payload = dict(historical, at=at.isoformat().replace("+00:00", "Z"))
                records = self.engine.predict(first, second, hours, payload)
        except EngineError as exc:
            if self.engine.batch:
                raise  # Restarting would silently change the batch weather snapshot.
            self.engine.stop()
            raise PredictionError(str(exc)) from exc
        requested = at.isoformat().replace("+00:00", "Z") if at else None
        return [dict(row, tx=first, rx=second, requested_at_utc=requested) for row in records]


def terminal_hour(utc):
    # The engine emits RFC 3339 UTC; seconds may carry nanosecond precision.
    return datetime.strptime(utc[:13], "%Y-%m-%dT%H").strftime("%d/%m/%y-%HZ")


def print_forecast(records):
    records = [output_record(record) for record in records]
    first = records[0]
    for role in ("tx", "rx"):
        station = first[role]
        print(f"{role.upper()} {station['callsign']}  {station['grid']}  "
              f"({station['lat']}, {station['lon']})")
    print(first["model"])
    print("N2WQ/GoCluster revision:", first["upstream_revision"])
    historical = first["weather"].get("mode") == "historical"
    last_time = None
    for row in records:
        if row["time_utc"] == last_time:
            continue
        last_time = row["time_utc"]
        weather = row["weather"]
        snapshot = weather.get("snapshot", {})
        if "EvaluatedAtUTC" in snapshot:
            snapshot["EvaluatedAtUTC"] = terminal_hour(snapshot["EvaluatedAtUTC"])
        for feed in snapshot.values():
            if isinstance(feed, dict) and "LastValidUTC" in feed:
                feed["LastValidUTC"] = terminal_hour(feed["LastValidUTC"]) if feed.get("HasValid") else None
        if historical:
            print("Historical UTC:", datetime.strptime(last_time[:16], "%Y-%m-%dT%H:%M").strftime("%d/%m/%Y %H:%M"))
        label = fallback_label(weather)
        if label:
            print(label)
        print("Space weather:", json.dumps(weather, ensure_ascii=False))
        if not historical:
            break
    print("SNR in dB on the 100 W WSPR scale (2500 Hz). Sigma in dB.")
    headers = ("UTC", "Band", "MHz", "SP SNR", "SP sigma", "LP used", "LP SNR",
               "LP sigma", "Total SNR", "Total sigma", "LP weight")
    keys = ("band", "freq_mhz", "snr_sp_db", "sigma_sp_db", "lp_evaluated",
            "snr_lp_db", "sigma_lp_db", "snr_total_db", "sigma_total_db")
    rows = [headers]
    for record in records:
        values = [str(record[key]) for key in keys]
        at = record["time_utc"]
        displayed = (datetime.strptime(at[:16], "%Y-%m-%dT%H:%M").strftime("%d/%m/%Y %H:%M")
                     if historical else terminal_hour(at))
        rows.append((displayed, *values, f'{record["weight_lp_pct"]}%'))
    widths = [max(map(len, column)) for column in zip(*rows)]
    for row in rows:
        print("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip())


def input_lines(stream):
    """Drain oversized lines in bounded pieces so subsequent pairs still run."""
    while True:
        line = stream.readline(4097)
        if not line:
            return
        if len(line) > 4096:
            while line and not line.endswith("\n"):
                line = stream.readline(4097)
            yield None
        else:
            yield line.strip()


def parse_pair(line):
    if line is None:
        raise PredictionError("Input line exceeds 4096 characters")
    parts = line.split()
    if len(parts) != 2:
        raise PredictionError("Expected two whitespace-separated callsigns")
    return tuple(normalize_call(call) for call in parts)


def parse_batch_line(line, at, hours):
    if line is None:
        raise PredictionError("Input line exceeds 4096 characters")
    fields = line.split()
    if len(fields) == 4:
        at = parse_at(" ".join(fields[2:]), hours)
    elif len(fields) != 2:
        raise PredictionError("Expected two callsigns, optionally followed by DD/MM/YYYY HH:MM")
    return normalize_call(fields[0]), normalize_call(fields[1]), at


def batch_locations(cache, lookup, pairs):
    # Each batch pins the first SH6 answer for a callsign, including misses.
    calls = list(dict.fromkeys(call for _, (tx, rx, _) in pairs for call in (tx, rx)))
    placeholders = ",".join("?" for _ in calls)
    cached = {call: (grid, present) for call, grid, present in cache.execute(
        f"SELECT call, grid, present FROM locations WHERE call IN ({placeholders})", calls)}
    missing = [call for call in calls if call not in cached]
    if missing:
        found = lookup.resolve(missing)
        for call in missing:
            grid = found.get(call)
            # Preserve pair-specific lookup errors without retaining unbounded response strings.
            if grid is not None and (not isinstance(grid, str) or len(grid) > 16):
                grid = "invalid"
            cached[call] = (grid, call in found)
        with cache:
            cache.executemany("INSERT INTO locations VALUES (?, ?, ?)",
                              ((call, *cached[call]) for call in missing))
    return {call: grid for call, (grid, present) in cached.items() if present}



def batch_file(service, stream, hours, at=None):
    # An empty SQLite filename gives a private disk-backed database deleted on close.
    with closing(sqlite3.connect("")) as cache:
        cache.execute("PRAGMA page_size=4096")
        cache.execute("PRAGMA max_page_count=32768")  # 128 MiB of resolved endpoints per run
        cache.execute("CREATE TABLE locations (call TEXT PRIMARY KEY, grid TEXT, present INTEGER) WITHOUT ROWID")
        return process_batch(service, stream, hours, at, cache)


def process_batch(service, stream, hours, at, cache):
    errors = False
    numbered = enumerate(input_lines(stream), 1)
    while True:
        chunk = list(islice(numbered, BATCH_PAIRS))
        if not chunk:
            break
        pairs = []
        for number, line in chunk:
            if line == "":
                continue
            try:
                pairs.append((number, parse_batch_line(line, at, hours)))
            except PredictionError as exc:
                print(f"Line {number}: {exc}", file=sys.stderr)
                errors = True
        if not pairs:
            continue
        try:
            locations = batch_locations(cache, service.lookup, pairs)
        except PredictionError as exc:
            for number, pair in pairs:
                print(f"Line {number} ({pair[0]} {pair[1]}): {exc}", file=sys.stderr)
            errors = True
            continue
        for number, (tx, rx, row_at) in pairs:
            try:
                records = service.predict(tx, rx, hours, locations, at=row_at)
            except PredictionError as exc:
                print(f"Line {number} ({tx} {rx}): {exc}", file=sys.stderr)
                errors = True
                continue
            for record in records:
                print(json.dumps(output_record(record), separators=(",", ":"), allow_nan=False))
    return int(errors)


def interactive(service, calls, hours, at=None):
    pair = calls
    lines = input_lines(sys.stdin)
    while True:
        try:
            if not pair:
                if sys.stdin.isatty():
                    print("Enter two callsigns (EOF to exit): ", end="", flush=True, file=sys.stderr)
                pair = parse_pair(next(lines))
            print_forecast(service.predict(*pair, hours, at=at))
        except StopIteration:
            return 0
        except PredictionError as exc:
            print(exc, file=sys.stderr)
        pair = None


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 1 and argv[0] in ("install", "update", "version", "--version"):
        return updater.command(argv[0].lstrip("-"))
    parser = argparse.ArgumentParser(
        prog="sondaml", description=__doc__,
        epilog="Manage the tested N2WQ engine with: sondaml install | update | version")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--batch", metavar="FILE", help="read explicit pairs and emit JSON Lines")
    mode.add_argument("--gui", action="store_true", help="open the two-callsign window")
    parser.add_argument("--at", metavar='"DD/MM/YYYY HH:MM"', help="historical start time in UTC")
    parser.add_argument("--hours", type=int, default=1, metavar="1..24", help="forecast hours (default: 1)")
    parser.add_argument("calls", nargs="*", metavar="CALLSIGN")
    args = parser.parse_args(argv)
    if not 1 <= args.hours <= 24:
        parser.error("--hours must be between 1 and 24")
    if args.calls and (len(args.calls) != 2 or args.gui or args.batch):
        parser.error("supply two callsigns, --gui, or --batch FILE")
    try:
        at = parse_at(args.at, args.hours) if args.at is not None else None
    except PredictionError as exc:
        parser.error(str(exc))
    notice = updater.update_notice()
    if notice:
        print(notice, file=sys.stderr)
    service = Predictor(batch=args.batch is not None)
    try:
        if args.gui:
            try:
                import gui
            except ImportError as exc:
                raise EngineError(f"GUI unavailable: {exc}. Use a Python installation with Tk.") from exc
            try:
                return gui.run(service, args.hours, at=at, notice=notice) or 0
            except RuntimeError as exc:
                raise EngineError(f"GUI unavailable: {exc}") from exc
        if args.batch is not None:
            stream = nullcontext(sys.stdin) if args.batch == "-" else open(
                args.batch, encoding="utf-8-sig", errors="replace")
            with stream as source:
                return batch_file(service, source, args.hours, at)
        return interactive(service, args.calls, args.hours, at)
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 1
    except (EngineError, HistoricalStorageError, OSError, sqlite3.Error) as exc:
        print(exc, file=sys.stderr)
        return 2
    finally:
        service.close()


if __name__ == "__main__":
    if sys.argv[1:] == ["--sh6-lookup-worker"]:
        lookup_worker()
    else:
        sys.exit(main())
