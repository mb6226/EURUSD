import argparse
import csv
import json
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent
MANIFEST_PATTERN = "*-local-download-manifest.csv"
INDEX_PATH = ROOT / "local-downloaded-bi5.csv"
PROGRESS_PATH = ROOT / "local-download-progress.json"
MEGA_RECEIPTS_PATH = ROOT / "mega-transferred-bi5.csv"
SUCCESS_STATUSES = {"downloaded_and_verified", "already_local"}
INDEX_FIELDS = (
    "hour_utc",
    "relative_path",
    "compressed_bytes",
    "tick_count",
    "sha256",
    "storage_state",
    "mega_verified_at_utc",
)


def atomic_write(path, content):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(content, encoding="utf-8", newline="")
    if not replace_with_retries(temporary, path):
        raise PermissionError(f"Could not replace locked report: {path}")


def replace_with_retries(temporary, path):
    for delay in (0.05, 0.1, 0.25, 0.5, 1.0):
        try:
            temporary.replace(path)
            return True
        except PermissionError:
            time.sleep(delay)
    return False


def read_manifests():
    latest_rows = {}
    row_update_times = {}
    successful_hours = {}
    last_manifest_update = None
    latest_manifest_hour = None

    for manifest_path in sorted(ROOT.rglob(MANIFEST_PATTERN)):
        if manifest_path == INDEX_PATH or manifest_path == PROGRESS_PATH:
            continue
        manifest_update = manifest_path.stat().st_mtime
        try:
            manifest_rows = []
            with manifest_path.open("r", encoding="utf-8", newline="") as source:
                for row in csv.DictReader(source):
                    hour = row.get("hour_utc")
                    status = row.get("status")
                    if not hour or not status:
                        continue
                    latest_rows[hour] = row
                    row_update_times[hour] = manifest_update
                    if status in SUCCESS_STATUSES:
                        successful_hours[hour] = row
                    else:
                        successful_hours.pop(hour, None)
                    manifest_rows.append(hour)
            if manifest_rows and (
                last_manifest_update is None
                or manifest_update >= last_manifest_update
            ):
                last_manifest_update = manifest_update
                latest_manifest_hour = manifest_rows[-1]
        except (OSError, csv.Error):
            continue

    return (
        latest_rows,
        row_update_times,
        successful_hours,
        last_manifest_update,
        latest_manifest_hour,
    )


def read_mega_receipts():
    receipts = {}
    if not MEGA_RECEIPTS_PATH.is_file():
        return receipts
    with MEGA_RECEIPTS_PATH.open("r", encoding="utf-8", newline="") as source:
        for row in csv.DictReader(source):
            relative_path = row.get("relative_path")
            if relative_path:
                receipts[relative_path] = row
    return receipts


def hour_path(hour):
    parsed = datetime.strptime(hour, "%Y-%m-%dT%H:00:00Z")
    return (
        ROOT
        / f"{parsed.year:04d}"
        / f"{parsed.month:02d}"
        / parsed.strftime("%Y-%m-%d")
        / f"{parsed.hour:02d}h_ticks.bi5"
    )


def refresh():
    (
        latest_rows,
        row_update_times,
        successful_hours,
        last_manifest_update,
        latest_manifest_hour,
    ) = read_manifests()
    status_counts = Counter(row["status"] for row in latest_rows.values())
    queued = sorted(
        hour
        for hour, row in latest_rows.items()
        if row["status"] == "request_queued"
    )
    in_progress = sorted(
        hour
        for hour, row in latest_rows.items()
        if row["status"] == "download_in_progress"
    )
    active_cutoff = time.time() - 120
    in_progress_hours = [
        hour for hour in in_progress if row_update_times[hour] >= active_cutoff
    ]
    stale_in_progress_hours = [
        hour for hour in in_progress if row_update_times[hour] < active_cutoff
    ]
    queued_hours = [hour for hour in queued if row_update_times[hour] >= active_cutoff]
    stale_queued_hours = [hour for hour in queued if row_update_times[hour] < active_cutoff]
    status_counts.pop("download_in_progress", None)
    status_counts.pop("request_queued", None)
    if in_progress_hours:
        status_counts["download_in_progress"] = len(in_progress_hours)
    if stale_in_progress_hours:
        status_counts["stale_download_in_progress"] = len(stale_in_progress_hours)
    if queued_hours:
        status_counts["request_queued"] = len(queued_hours)
    if stale_queued_hours:
        status_counts["stale_request_queued"] = len(stale_queued_hours)
    index_rows = []
    successful_bytes = 0
    successful_ticks = 0
    missing_success_files = 0
    local_bi5_bytes = 0
    local_bi5_files = 0
    mega_verified_bytes = 0
    mega_verified_files = 0
    mega_receipts = read_mega_receipts()

    for hour, row in sorted(successful_hours.items()):
        file_path = hour_path(hour)
        relative_path = file_path.relative_to(ROOT).as_posix()
        receipt = mega_receipts.get(relative_path)
        local_present = file_path.is_file()
        if not local_present and not receipt:
            missing_success_files += 1
            continue
        manifest_size = int(row.get("compressed_bytes") or 0)
        receipt_size = int(receipt.get("compressed_bytes") or 0) if receipt else 0
        size = file_path.stat().st_size if local_present else receipt_size or manifest_size
        if local_present:
            local_bi5_files += 1
            local_bi5_bytes += size
        if receipt:
            mega_verified_files += 1
            mega_verified_bytes += receipt_size or size
        tick_count = int(row.get("tick_count") or 0)
        successful_bytes += size
        successful_ticks += tick_count
        index_rows.append(
            {
                "hour_utc": hour,
                "relative_path": relative_path,
                "compressed_bytes": size,
                "tick_count": tick_count,
                "sha256": row.get("sha256") or (receipt.get("sha256", "") if receipt else ""),
                "storage_state": (
                    "local_and_mega"
                    if local_present and receipt
                    else "local_only"
                    if local_present
                    else "mega_only"
                ),
                "mega_verified_at_utc": receipt.get("verified_at_utc", "") if receipt else "",
            }
        )

    with INDEX_PATH.with_suffix(INDEX_PATH.suffix + ".tmp").open(
        "w", encoding="utf-8", newline=""
    ) as output:
        writer = csv.DictWriter(output, fieldnames=INDEX_FIELDS)
        writer.writeheader()
        writer.writerows(index_rows)
    index_updated = replace_with_retries(
        INDEX_PATH.with_suffix(INDEX_PATH.suffix + ".tmp"),
        INDEX_PATH,
    )

    progress = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "unique_hour_slots_with_manifest_status": len(latest_rows),
        "latest_processed_hour_utc": latest_manifest_hour,
        "queued_hours_utc": queued_hours,
        "in_progress_hours_utc": in_progress_hours,
        "stale_queued_hours_utc": stale_queued_hours,
        "stale_in_progress_hours_utc": stale_in_progress_hours,
        "successful_downloads": len(index_rows),
        "successful_download_bytes": successful_bytes,
        "successful_download_mib": round(successful_bytes / (1024 * 1024), 3),
        "successful_download_ticks": successful_ticks,
        "successful_download_files_missing": missing_success_files,
        "local_bi5_files": local_bi5_files,
        "local_bi5_bytes": local_bi5_bytes,
        "mega_verified_files": mega_verified_files,
        "mega_verified_bytes": mega_verified_bytes,
        "index_updated_this_refresh": index_updated,
        "latest_status_counts": dict(status_counts),
        "last_manifest_update_utc": (
            datetime.fromtimestamp(last_manifest_update, timezone.utc).isoformat()
            if last_manifest_update
            else None
        ),
    }
    atomic_write(PROGRESS_PATH, json.dumps(progress, indent=2) + "\n")
    return progress


def print_progress(progress):
    counts = progress["latest_status_counts"]
    unresolved = sum(
        count
        for status, count in counts.items()
        if status.endswith("_unresolved") or status == "invalid_existing_bi5"
    )
    print(
        "{updated} | slots={slots:,} | downloaded={count:,} | "
        "size={mib:,.2f} MiB | local={local:,} | MEGA={mega:,} | "
        "queued={queued:,} | in-flight={active} | "
        "stale={stale:,} | unresolved={unresolved:,} | latest={latest}".format(
            updated=progress["updated_at_utc"],
            slots=progress["unique_hour_slots_with_manifest_status"],
            count=progress["successful_downloads"],
            mib=progress["successful_download_mib"],
            local=progress["local_bi5_files"],
            mega=progress["mega_verified_files"],
            queued=len(progress["queued_hours_utc"]),
            active=",".join(progress["in_progress_hours_utc"]) or "-",
            stale=len(progress["stale_in_progress_hours_utc"]),
            unresolved=unresolved,
            latest=progress["latest_processed_hour_utc"] or "-",
        ),
        flush=True,
    )


def main():
    parser = argparse.ArgumentParser(
        description="Build a live index and progress report for EURUSD BI5 downloads."
    )
    parser.add_argument("--watch", action="store_true", help="Refresh continuously.")
    parser.add_argument("--interval", type=float, default=5.0)
    args = parser.parse_args()
    if args.interval <= 0:
        parser.error("--interval must be positive")

    while True:
        try:
            print_progress(refresh())
        except OSError as error:
            print(f"Monitor refresh deferred: {error}", flush=True)
        if not args.watch:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
