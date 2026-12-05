# EURUSD Dukascopy BI5 archive

Downloads Dukascopy EURUSD hourly tick files in the original compressed BI5
format. No third-party Python packages are required.

## Run locally

```powershell
python -B .\download_eurusd_bi5.py --start-date 2004-03-01 --end-date 2004-03-01 --workers 20 --request-interval-seconds 1
python -B .\monitor_eurusd_bi5.py --watch --interval 10
```

The downloader resumes by validating and preserving existing BI5 files. It
uses up to 20 workers, while a shared FIFO limiter starts no more than one
HTTP request per second. The monitor builds `local-downloaded-bi5.csv` with
successful file paths, sizes, tick counts, and hashes, and
`local-download-progress.json` with current totals and queued requests.

HTTP 404 and empty HTTP 200 responses are recorded as unresolved, not as
verified market-closed hours. Saturday and Sunday-before-open hours are skipped
according to the EURUSD weekly market schedule.

## Run in GitHub Actions

Use **Actions → Download EURUSD Dukascopy BI5 → Run workflow** and provide
inclusive UTC start and end dates. The workflow runs the same 20-worker,
one-request-per-second downloader and live CSV monitor. BI5 files and reports
are uploaded as an artifact for 30 days; they are not committed to the
repository. GitHub-hosted jobs have a six-hour limit, so split large date
ranges across multiple runs and download each artifact before it expires.
