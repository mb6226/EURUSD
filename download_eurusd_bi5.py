import argparse
import csv
import hashlib
import json
import lzma
import random
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from pathlib import Path
from threading import Condition, Lock


ROOT = Path(__file__).resolve().parent
BASE_URL = "https://datafeed.dukascopy.com/datafeed/EURUSD"
MANIFEST_LOCK = Lock()
CSV_FIELDS = (
    "hour_utc",
    "status",
    "compressed_bytes",
    "tick_count",
    "sha256",
    "detail",
)


class FifoRequestRateLimiter:
    def __init__(self, interval_seconds):
        self.interval_seconds = interval_seconds
        self.condition = Condition()
        self.next_ticket = 0
        self.serving_ticket = 0
        self.last_request_started = 0.0

    def wait_turn(self, on_request_start):
        with self.condition:
            ticket = self.next_ticket
            self.next_ticket += 1
            while ticket != self.serving_ticket:
                self.condition.wait()

            wait_seconds = (
                self.last_request_started
                + self.interval_seconds
                - time.monotonic()
            )
            while wait_seconds > 0:
                self.condition.wait(wait_seconds)
                wait_seconds = (
                    self.last_request_started
                    + self.interval_seconds
                    - time.monotonic()
                )

            self.last_request_started = time.monotonic()
            self.serving_ticket += 1
            self.condition.notify_all()

        on_request_start()


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def validate_bi5(payload):
    if not payload:
        raise ValueError("empty BI5 response")
    decoded = lzma.decompress(payload, format=lzma.FORMAT_ALONE)
    if not decoded or len(decoded) % 20:
        raise ValueError("decompressed BI5 is not a non-empty sequence of 20-byte ticks")
    return len(decoded) // 20


def is_scheduled_market_closed(hour):
    return hour.weekday() == 5 or (hour.weekday() == 6 and hour.hour < 21)


def write_json_atomic(path, data):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def fetch_hour(hour, attempts, timeout, request_limiter, on_request_start):
    url = (
        f"{BASE_URL}/{hour.year}/{hour.month - 1:02d}/{hour.day:02d}/"
        f"{hour.hour:02d}h_ticks.bi5"
    )
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "EURUSD-BI5-Archive/1.0"},
    )
    for attempt in range(1, attempts + 1):
        try:
            request_limiter.wait_turn(
                lambda: on_request_start(attempt)
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = response.read()
                if response.status != 200:
                    return "http_error_unresolved", None, f"HTTP {response.status}"
                if not payload:
                    return "http_200_empty_unresolved", None, "HTTP 200 with an empty body"
                try:
                    ticks = validate_bi5(payload)
                except (lzma.LZMAError, ValueError) as error:
                    return "invalid_bi5_unresolved", None, str(error)
                return "downloaded_and_verified", (payload, ticks, url), ""
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return "http_404_unresolved", None, "HTTP 404; not classified as a verified empty hour"
            if error.code not in (408, 425, 429) and error.code < 500:
                return "http_error_unresolved", None, f"HTTP {error.code}"
            detail = f"HTTP {error.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            detail = str(error)

        if attempt < attempts:
            delay = min(2 ** attempt, 10) + random.uniform(0, 1)
            time.sleep(delay)
    return "download_error_unresolved", None, detail


def record_result(manifest_path, row):
    with MANIFEST_LOCK:
        write_header = not manifest_path.exists()
        with manifest_path.open("a", encoding="utf-8", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=CSV_FIELDS)
            if write_header:
                writer.writeheader()
            writer.writerow(row)


def process_hour(hour, args):
    month_key = hour.strftime("%Y-%m")
    month_dir = ROOT / f"{hour.year:04d}" / f"{hour.month:02d}"
    month_dir.mkdir(parents=True, exist_ok=True)
    day_dir = month_dir / hour.strftime("%Y-%m-%d")
    filename = f"{hour.hour:02d}h_ticks.bi5"
    target = day_dir / filename
    empty_marker = day_dir / f"{filename}.verified-empty.json"
    manifest_path = month_dir / f"{month_key}-local-download-manifest.csv"

    status = ""
    compressed_bytes = 0
    tick_count = 0
    sha256 = ""
    detail = ""
    if target.is_file():
        try:
            tick_count = validate_bi5(target.read_bytes())
            compressed_bytes = target.stat().st_size
            status = "already_local"
            detail = "Existing BI5 passed LZMA and tick-record validation."
        except (OSError, lzma.LZMAError, ValueError) as error:
            status = "invalid_existing_bi5"
            detail = f"Existing file preserved; validation failed: {error}"
    elif empty_marker.is_file():
        status = "already_verified_empty"
        detail = "Existing verified market-closed marker."
    elif is_scheduled_market_closed(hour):
        day_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(
            empty_marker,
            {
                "instrument": "EURUSD",
                "hour_utc": hour.strftime("%Y-%m-%dT%H:00:00Z"),
                "status": "verified_empty_market_closed",
                "tick_count": 0,
                "source": "Dukascopy weekly EURUSD market schedule",
                "verification_basis": (
                    "Saturday is closed; Sunday trading opens at 21:00 UTC."
                ),
                "datafeed_requested": False,
            },
        )
        status = "verified_empty_market_closed"
        detail = "Skipped by the established weekly market-closed schedule."
    else:
        hour_utc = hour.strftime("%Y-%m-%dT%H:00:00Z")
        record_result(
            manifest_path,
            {
                "hour_utc": hour_utc,
                "status": "request_queued",
                "compressed_bytes": 0,
                "tick_count": 0,
                "sha256": "",
                "detail": "Waiting for its FIFO turn under the global request rate limit.",
            },
        )

        def mark_request_started(attempt):
            record_result(
                manifest_path,
                {
                    "hour_utc": hour_utc,
                    "status": "download_in_progress",
                    "compressed_bytes": 0,
                    "tick_count": 0,
                    "sha256": "",
                    "detail": f"HTTP request attempt {attempt} started.",
                },
            )

        result, downloaded, detail = fetch_hour(
            hour,
            args.attempts,
            args.timeout,
            args.request_limiter,
            mark_request_started,
        )
        status = result
        if downloaded:
            payload, tick_count, _url = downloaded
            day_dir.mkdir(parents=True, exist_ok=True)
            temporary = target.with_suffix(target.suffix + ".part")
            temporary.write_bytes(payload)
            temporary.replace(target)
            compressed_bytes = len(payload)
            sha256 = hashlib.sha256(payload).hexdigest()
        time.sleep(args.request_delay_seconds)

    row = {
        "hour_utc": hour.strftime("%Y-%m-%dT%H:00:00Z"),
        "status": status,
        "compressed_bytes": compressed_bytes,
        "tick_count": tick_count,
        "sha256": sha256,
        "detail": detail,
    }
    record_result(manifest_path, row)
    return month_key, row


def process_day(hours, args):
    return [process_hour(hour, args) for hour in hours]


def write_month_summary(month_key, counts, args, start, end, run_started):
    year, month = (int(value) for value in month_key.split("-"))
    month_dir = ROOT / f"{year:04d}" / f"{month:02d}"
    summary_path = month_dir / f"{month_key}-local-download-summary.json"
    write_json_atomic(
        summary_path,
        {
            "instrument": "EURUSD",
            "source": "Dukascopy public hourly BI5 Datafeed",
            "run_started_utc": run_started,
            "range_start_utc": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "range_end_inclusive_utc": (end - timedelta(hours=1)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "hours_processed_this_run_in_month": sum(counts.values()),
            "status_counts_this_run_in_month": dict(counts),
            "destination": str(ROOT),
            "resume_enabled": True,
            "existing_bi5_objects_are_preserved": True,
            "http_404_is_not_classified_as_verified_empty": True,
            "download_concurrency_per_day": 1,
            "download_concurrency_across_days": args.workers,
            "request_interval_seconds": args.request_interval_seconds,
            "request_queue_order": "FIFO",
            "generated_at_utc": utc_now(),
        },
    )


def main():
    parser = argparse.ArgumentParser(
        description="Resumable download of Dukascopy EURUSD hourly BI5 history."
    )
    parser.add_argument("--start-date", type=date.fromisoformat, default=date(2003, 5, 4))
    parser.add_argument("--end-date", type=date.fromisoformat, default=date(2026, 12, 4))
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument("--request-delay-seconds", type=float, default=0)
    parser.add_argument("--request-interval-seconds", type=float, default=1.0)
    parser.add_argument("--workers", type=int, default=20)
    parser.add_argument("--limit-hours", type=int, default=0)
    args = parser.parse_args()
    if args.end_date < args.start_date:
        parser.error("--end-date must not precede --start-date")
    if (
        args.attempts < 1
        or args.timeout < 1
        or args.request_delay_seconds < 0
        or args.request_interval_seconds <= 0
        or args.workers < 1
        or args.workers > 20
    ):
        parser.error(
            "attempts, timeout, interval, and workers must be positive "
            "(workers <= 20); delay cannot be negative"
        )
    args.request_limiter = FifoRequestRateLimiter(args.request_interval_seconds)

    start = datetime.combine(args.start_date, datetime_time.min, timezone.utc)
    end = datetime.combine(args.end_date + timedelta(days=1), datetime_time.min, timezone.utc)
    total_hours = int((end - start).total_seconds() // 3600)
    if args.limit_hours:
        total_hours = min(total_hours, args.limit_hours)

    run_started = utc_now()
    hours_by_day = defaultdict(list)
    for offset in range(total_hours):
        hour = start + timedelta(hours=offset)
        hours_by_day[hour.date()].append(hour)

    counts_by_month = defaultdict(Counter)
    processed = 0
    completed_days = 0
    print(
        f"Starting {args.start_date} through {args.end_date}; "
        f"{total_hours:,} hourly slots; {args.workers} workers; "
        f"FIFO request queue, one request every "
        f"{args.request_interval_seconds:g}s"
    )
    try:
        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            futures = {
                executor.submit(process_day, hours, args): day
                for day, hours in hours_by_day.items()
            }
            for future in as_completed(futures):
                day_results = future.result()
                for month_key, row in day_results:
                    counts_by_month[month_key][row["status"]] += 1
                    processed += 1
                completed_days += 1
                for month_key in {month_key for month_key, _ in day_results}:
                    write_month_summary(
                        month_key,
                        counts_by_month[month_key],
                        args,
                        start,
                        end,
                        run_started,
                    )
                if completed_days % 10 == 0 or processed == total_hours:
                    downloaded = sum(
                        counts["downloaded_and_verified"]
                        for counts in counts_by_month.values()
                    )
                    print(
                        f"{processed:,}/{total_hours:,} hours; "
                        f"{completed_days:,} days complete; "
                        f"{downloaded:,} new BI5 files verified",
                        flush=True,
                    )
                if processed == total_hours:
                    print(
                        f"Finished through {day_results[-1][1]['hour_utc']}",
                        flush=True,
                    )
    except KeyboardInterrupt:
        print("Interrupted; downloaded BI5 files and manifest rows are retained.")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
