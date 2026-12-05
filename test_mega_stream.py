import csv
import tempfile
import unittest
from pathlib import Path
from subprocess import CalledProcessError
from unittest.mock import patch

import monitor_eurusd_bi5 as monitor
import stream_eurusd_bi5_to_mega as stream


class MegaStreamTests(unittest.TestCase):
    def test_batch_is_deleted_only_after_both_rclone_commands_succeed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "2004/03/2004-03-01/10h_ticks.bi5"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"verified BI5")
            receipt_path = root / "mega-transferred-bi5.csv"
            candidate = {
                "source": source,
                "relative_path": source.relative_to(root).as_posix(),
                "compressed_bytes": source.stat().st_size,
                "sha256": stream.sha256_file(source),
            }
            with (
                patch.object(stream, "ROOT", root),
                patch.object(stream, "RECEIPTS_PATH", receipt_path),
                patch.object(stream.subprocess, "run") as run,
            ):
                run.side_effect = [None, CalledProcessError(1, ["rclone", "check"])]
                with self.assertRaises(CalledProcessError):
                    stream.process_batch([candidate], "New remote:test")

            self.assertTrue(source.is_file())
            self.assertFalse(receipt_path.exists())

    def test_successful_batch_records_receipt_then_removes_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "2004/03/2004-03-01/10h_ticks.bi5"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"verified BI5")
            receipt_path = root / "mega-transferred-bi5.csv"
            candidate = {
                "source": source,
                "relative_path": source.relative_to(root).as_posix(),
                "compressed_bytes": source.stat().st_size,
                "sha256": stream.sha256_file(source),
            }
            with (
                patch.object(stream, "ROOT", root),
                patch.object(stream, "RECEIPTS_PATH", receipt_path),
                patch.object(stream.subprocess, "run") as run,
            ):
                self.assertEqual(
                    stream.process_batch([candidate], "New remote:test"),
                    1,
                )

            self.assertFalse(source.exists())
            with receipt_path.open("r", encoding="utf-8", newline="") as source_file:
                receipt = next(csv.DictReader(source_file))
            self.assertEqual(receipt["relative_path"], candidate["relative_path"])
            self.assertEqual(receipt["sha256"], candidate["sha256"])
            self.assertEqual(run.call_count, 2)

    def test_monitor_keeps_rows_for_files_verified_in_mega(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest_dir = root / "2004/03"
            manifest_dir.mkdir(parents=True)
            manifest = manifest_dir / "2004-03-local-download-manifest.csv"
            with manifest.open("w", encoding="utf-8", newline="") as output:
                writer = csv.DictWriter(
                    output,
                    fieldnames=(
                        "hour_utc",
                        "status",
                        "compressed_bytes",
                        "tick_count",
                        "sha256",
                        "detail",
                    ),
                )
                writer.writeheader()
                writer.writerow(
                    {
                        "hour_utc": "2004-03-01T10:00:00Z",
                        "status": "downloaded_and_verified",
                        "compressed_bytes": 12,
                        "tick_count": 1,
                        "sha256": "abc123",
                        "detail": "",
                    }
                )
            receipt_path = root / "mega-transferred-bi5.csv"
            with receipt_path.open("w", encoding="utf-8", newline="") as output:
                writer = csv.DictWriter(output, fieldnames=stream.RECEIPT_FIELDS)
                writer.writeheader()
                writer.writerow(
                    {
                        "relative_path": "2004/03/2004-03-01/10h_ticks.bi5",
                        "compressed_bytes": 12,
                        "sha256": "abc123",
                        "verified_at_utc": "2026-12-05T07:00:00+00:00",
                        "remote_path": "New remote:test/2004/03/2004-03-01/10h_ticks.bi5",
                    }
                )
            index_path = root / "local-downloaded-bi5.csv"
            progress_path = root / "local-download-progress.json"
            with (
                patch.object(monitor, "ROOT", root),
                patch.object(monitor, "INDEX_PATH", index_path),
                patch.object(monitor, "PROGRESS_PATH", progress_path),
                patch.object(monitor, "MEGA_RECEIPTS_PATH", receipt_path),
            ):
                progress = monitor.refresh()

            with index_path.open("r", encoding="utf-8", newline="") as source:
                row = next(csv.DictReader(source))
            self.assertEqual(row["storage_state"], "mega_only")
            self.assertEqual(progress["successful_downloads"], 1)
            self.assertEqual(progress["successful_download_files_missing"], 0)
            self.assertEqual(progress["mega_verified_files"], 1)


if __name__ == "__main__":
    unittest.main()
