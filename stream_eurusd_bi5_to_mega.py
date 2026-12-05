import argparse
import csv
import hashlib
import os
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent
MANIFEST_PATTERN = "*-local-download-manifest.csv"
RECEIPTS_PATH = ROOT / "mega-transferred-bi5.csv"
RECEIPT_FIELDS = (
    "relative_path",
    "compressed_bytes",
    "sha256",
    "verified_at_utc",
    "remote_path",
)
SUCCESS_STATUSES = {"downloaded_and_verified", "already_local"}


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def hour_path(hour):
    parsed = datetime.strptime(hour, "%Y-%m-%dT%H:00:00Z")
    return (
        ROOT
        / f"{parsed.year:04d}"
        / f"{parsed.month:02d}"
        / parsed.strftime("%Y-%m-%d")
        / f"{parsed.hour:02d}h_ticks.bi5"
    )


def read_successful_hours():
    latest_rows = {}
    for manifest_path in sorted(ROOT.rglob(MANIFEST_PATTERN)):
        with manifest_path.open("r", encoding="utf-8", newline="") as source:
            for row in csv.DictReader(source):
                hour = row.get("hour_utc")
                if hour:
                    latest_rows[hour] = row
    return {
        hour: row
        for hour, row in latest_rows.items()
        if row.get("status") in SUCCESS_STATUSES
    }


def read_receipts():
    receipts = {}
    if not RECEIPTS_PATH.is_file():
        return receipts
    with RECEIPTS_PATH.open("r", encoding="utf-8", newline="") as source:
        for row in csv.DictReader(source):
            relative_path = row.get("relative_path")
            if relative_path:
                receipts[relative_path] = row
    return receipts


def collect_candidates(settle_seconds, batch_size):
    cutoff = time.time() - settle_seconds
    receipts = read_receipts()
    candidates = []
    for hour, row in sorted(read_successful_hours().items()):
        source = hour_path(hour)
        if not source.is_file() or source.stat().st_mtime > cutoff:
            continue
        relative_path = source.relative_to(ROOT).as_posix()
        size = source.stat().st_size
        manifest_size = int(row.get("compressed_bytes") or 0)
        if manifest_size and size != manifest_size:
            print(f"Skipping size mismatch: {relative_path}", flush=True)
            continue
        digest = sha256_file(source)
        manifest_digest = row.get("sha256") or ""
        if manifest_digest and digest != manifest_digest:
            print(f"Skipping SHA-256 mismatch: {relative_path}", flush=True)
            continue
        receipt = receipts.get(relative_path)
        if receipt and (
            int(receipt.get("compressed_bytes") or 0) != size
            or receipt.get("sha256") != digest
        ):
            print(f"Skipping file changed since MEGA verification: {relative_path}", flush=True)
            continue
        candidates.append(
            {
                "source": source,
                "relative_path": relative_path,
                "compressed_bytes": size,
                "sha256": digest,
            }
        )
        if len(candidates) >= batch_size:
            break
    return candidates


def write_receipts(rows):
    temporary = RECEIPTS_PATH.with_suffix(RECEIPTS_PATH.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=RECEIPT_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(RECEIPTS_PATH)


def process_batch(candidates, destination):
    if not candidates:
        print("No stable verified BI5 files are ready.", flush=True)
        return 0

    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="",
        suffix=".rclone-files",
        dir=ROOT,
        delete=False,
    ) as file_list:
        for candidate in candidates:
            file_list.write(candidate["relative_path"] + "\n")
        list_path = Path(file_list.name)

    try:
        subprocess.run(
            [
                "rclone",
                "copy",
                str(ROOT),
                destination,
                "--files-from",
                str(list_path),
                "--transfers",
                "4",
                "--checkers",
                "4",
                "--retries",
                "3",
                "--low-level-retries",
                "10",
            ],
            check=True,
        )
        subprocess.run(
            [
                "rclone",
                "check",
                str(ROOT),
                destination,
                "--files-from",
                str(list_path),
                "--one-way",
                "--download",
            ],
            check=True,
        )
    finally:
        list_path.unlink(missing_ok=True)

    receipts = read_receipts()
    verified_at = datetime.now(timezone.utc).isoformat()
    newly_verified = []
    for candidate in candidates:
        source = candidate["source"]
        if (
            not source.is_file()
            or source.stat().st_size != candidate["compressed_bytes"]
            or sha256_file(source) != candidate["sha256"]
        ):
            print(f"Source changed after verification; keeping it: {candidate['relative_path']}", flush=True)
            continue
        relative_path = candidate["relative_path"]
        remote_path = f"{destination.rstrip('/')}/{relative_path}"
        receipt = {
            "relative_path": relative_path,
            "compressed_bytes": candidate["compressed_bytes"],
            "sha256": candidate["sha256"],
            "verified_at_utc": verified_at,
            "remote_path": remote_path,
        }
        receipts[relative_path] = receipt
        newly_verified.append((source, relative_path))

    if newly_verified:
        write_receipts(sorted(receipts.values(), key=lambda row: row["relative_path"]))

    removed = 0
    for source, relative_path in newly_verified:
        source.unlink()
        removed += 1
        print(f"Verified on MEGA and removed VPS copy: {relative_path}", flush=True)
    return removed


def main():
    parser = argparse.ArgumentParser(
        description="Stream stable, validated EURUSD BI5 files to MEGA."
    )
    parser.add_argument("--destination", required=True)
    parser.add_argument("--interval-seconds", type=int, default=1800)
    parser.add_argument("--settle-seconds", type=int, default=300)
    parser.add_argument("--batch-size", type=int, default=5000)
    parser.add_argument("--once", action="store_true", help="Run one transfer cycle.")
    parser.add_argument("--dry-run", action="store_true", help="List candidates without changing files.")
    args = parser.parse_args()
    if args.interval_seconds < 1 or args.settle_seconds < 0 or args.batch_size < 1:
        parser.error("interval and batch size must be positive; settle time cannot be negative")

    while True:
        candidates = collect_candidates(args.settle_seconds, args.batch_size)
        if args.dry_run:
            if candidates:
                for candidate in candidates:
                    print(
                        f"Would transfer {candidate['relative_path']} "
                        f"({candidate['compressed_bytes']} bytes)",
                        flush=True,
                    )
            else:
                print("No stable verified BI5 files are ready.", flush=True)
            break
        try:
            process_batch(candidates, args.destination)
        except subprocess.CalledProcessError as error:
            print(
                f"rclone command failed with exit code {error.returncode}; "
                "no files from this batch were removed.",
                flush=True,
            )
        if args.once:
            break
        time.sleep(args.interval_seconds)


if __name__ == "__main__":
    main()
