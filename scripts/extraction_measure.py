"""Extraction-pattern measurement + one-source streaming spike (T09).

Measures the current YouTube media path (yt-dlp download to temp dir) vs a
streaming spike (chunked HTTP download writing incrementally, never holding
the payload in memory) against the same deterministic local fixture.
Each mode runs in a fresh subprocess so peak RSS (RUSAGE_SELF of the
worker) is comparable. Acceptance shape: two runs per mode produce
identical output hashes across all four runs, temp bytes after the run
stay bounded to the single output file, and the report carries a
before/after MiB table. "Keep current" is a valid spike outcome when the
streamed path shows no material gain.

Usage: python scripts/extraction_measure.py [--size-bytes N]
       [--write-report docs/research/2026-12-16-extraction-measurement.md]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import resource
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FIXTURE_SIZE = 2 * 1024 * 1024


def fixture_bytes(size: int = FIXTURE_SIZE) -> bytes:
    return random.Random(42).randbytes(size)


class _FixtureHandler(BaseHTTPRequestHandler):
    payload = b""

    def do_GET(self):  # noqa: N802 - http.server API
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        self.wfile.write(self.payload)

    def log_message(self, *args):
        pass


def _dir_bytes(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _metrics(mode: str, started: float, outdir: Path, output: Path) -> dict:
    return {
        "mode": mode,
        "seconds": round(time.monotonic() - started, 3),
        "peak_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
        "output_size": output.stat().st_size,
        "output_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        "temp_after_bytes": _dir_bytes(outdir),
    }


def _run_current(url: str, outdir: Path) -> dict:
    import yt_dlp

    started = time.monotonic()
    outdir.mkdir(parents=True, exist_ok=True)
    with yt_dlp.YoutubeDL({
        "outtmpl": str(outdir / "fixture.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "format": "best",
    }) as ydl:
        info = ydl.extract_info(url, download=True)
    files = [p for p in outdir.iterdir() if p.is_file() and not p.name.endswith(".part")]
    if not files:
        raise RuntimeError(f"yt-dlp produced no output file (info id={info.get('id') if info else None})")
    return _metrics("current", started, outdir, max(files, key=lambda p: p.stat().st_size))


def _run_streamed(url: str, outdir: Path) -> dict:
    started = time.monotonic()
    outdir.mkdir(parents=True, exist_ok=True)
    output = outdir / "fixture.mp4"
    req = urllib.request.Request(url, headers={"User-Agent": "uc-extraction-measure/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp, output.open("wb") as fh:
        while chunk := resp.read(64 * 1024):
            fh.write(chunk)
    return _metrics("streamed", started, outdir, output)


def _worker(mode: str, url: str, outdir: str) -> int:
    result = _run_current(url, Path(outdir)) if mode == "current" else _run_streamed(url, Path(outdir))
    print(json.dumps(result, sort_keys=True))
    return 0


def build_report(runs: list[dict], fixture_size: int, fixture_sha256: str) -> str:
    hashes = {r["output_sha256"] for r in runs}
    by_mode: dict[str, list[dict]] = {}
    for run in runs:
        by_mode.setdefault(run["mode"], []).append(run)

    def avg(mode: str, key: str) -> float:
        values = [r[key] for r in by_mode.get(mode, [])]
        return round(sum(values) / len(values), 1) if values else 0.0

    cur_rss, str_rss = avg("current", "peak_rss_mb"), avg("streamed", "peak_rss_mb")
    adopt = len(hashes) == 1 and str_rss < cur_rss * 0.8
    verdict = (
        "ADOPT for the direct-media download stage: streamed path matches hashes "
        "with materially lower peak RSS. yt-dlp extraction is still required for "
        "platform page URLs (format selection/extractor logic); at this 2MiB "
        "fixture size much of the RSS delta is yt-dlp interpreter overhead, so "
        "treat the saving as a floor, not a proportion."
        if adopt else
        "KEEP CURRENT: no material RSS gain (or hash mismatch) — streaming spike not adopted."
    )
    lines = [
        "# Extraction measurement + streaming spike (T09)",
        "",
        "Fixture: deterministic pseudo-random payload served over loopback HTTP;",
        "current = collector's yt-dlp download-to-temp path;",
        "streamed = chunked HTTP download (64KiB reads, incremental write).",
        "Peak RSS measured per worker subprocess (RUSAGE_SELF ru_maxrss).",
        "",
        f"- fixture size: {fixture_size} bytes",
        f"- fixture sha256: {fixture_sha256}",
        f"- runs: {len(runs)} (2 per mode), distinct output hashes: {len(hashes)}",
        "",
        "| mode | peak RSS MB (avg) | temp after (avg B) | seconds (avg) |",
        "|---|---|---|---|",
    ]
    for mode in ("current", "streamed"):
        lines.append(
            f"| {mode} | {avg(mode, 'peak_rss_mb')} | {avg(mode, 'temp_after_bytes'):.0f} "
            f"| {avg(mode, 'seconds')} |"
        )
    lines += [
        "",
        f"Verdict: {verdict}",
        "",
        "Per-run metrics:",
        "",
        "```json",
        json.dumps(runs, indent=2, sort_keys=True),
        "```",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extraction measurement + streaming spike (T09)")
    parser.add_argument("--worker", choices=["current", "streamed"], default="")
    parser.add_argument("--url", default="")
    parser.add_argument("--outdir", default="")
    parser.add_argument("--size-bytes", type=int, default=FIXTURE_SIZE)
    parser.add_argument("--write-report", default="")
    args = parser.parse_args(argv)

    if args.worker:
        return _worker(args.worker, args.url, args.outdir)

    payload = fixture_bytes(args.size_bytes)
    _FixtureHandler.payload = payload
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/fixture.mp4"
    runs: list[dict] = []
    try:
        for mode in ("current", "streamed", "current", "streamed"):
            outdir = Path(tempfile.mkdtemp(prefix=f"uc-measure-{mode}-"))
            proc = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "--worker", mode,
                 "--url", url, "--outdir", str(outdir)],
                capture_output=True, text=True, timeout=300,
            )
            if proc.returncode != 0:
                print(f"worker {mode} failed rc={proc.returncode}:\n{proc.stderr[-800:]}", file=sys.stderr)
                return 1
            runs.append(json.loads(proc.stdout.strip().splitlines()[-1]))
    finally:
        server.shutdown()

    report = build_report(runs, len(payload), hashlib.sha256(payload).hexdigest())
    if args.write_report:
        Path(args.write_report).write_text(report, encoding="utf-8")
    print(report)
    hashes = {r["output_sha256"] for r in runs}
    return 0 if len(hashes) == 1 else 1


if __name__ == "__main__":
    sys.exit(main())
