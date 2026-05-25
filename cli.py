# cli.py — LinkedIn Profile Checker CLI
# =======================================
# Auto-selects mode: Voyager (cookies/) or oembed (cookieless fallback).
#
# Usage:
#   python cli.py --url https://linkedin.com/in/williamhgates
#   python cli.py --csv profiles.csv
#   python cli.py --csv profiles.csv --output results.csv --concurrency 20

import argparse
import csv
import json
import logging
import os
import sys
import time
from datetime import datetime

from checker import check_batch, check_single, extract_slug, ProfileStatus
from checker_config import OEMBED_CONCURRENCY, DEFAULT_OUTPUT_DIR

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-7s │ %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("cli")

STATUS_EMOJI = {
    ProfileStatus.VALID:                "✅",
    ProfileStatus.INVALID:              "❌",
    ProfileStatus.PRIVATE_OR_NOT_FOUND: "🔒",
    ProfileStatus.UNKNOWN:              "❓",
    ProfileStatus.RATE_LIMITED:         "⏳",
    ProfileStatus.COOKIE_DEAD:          "☠️",
}

COLUMN_CANDIDATES = [
    "person_linkedin_url", "linkedin_url", "linkedin",
    "url", "profile_url", "linkedin_profile",
]


def load_urls_from_csv(path: str) -> list[str]:
    if not os.path.exists(path):
        log.error(f"File not found: {path}")
        sys.exit(1)

    with open(path, newline="", encoding="utf-8-sig") as f:
        reader  = csv.DictReader(f)
        headers = reader.fieldnames or []
        col     = next((c for c in COLUMN_CANDIDATES if c in headers), None)
        if not col:
            col = next((h for h in headers if "linkedin" in h.lower()), None)
        if not col:
            log.error(f"No LinkedIn URL column found. Headers: {headers}")
            sys.exit(1)

        log.info(f"Reading from column: '{col}'")
        urls = [
            (row.get(col) or "").strip()
            for row in reader
            if extract_slug((row.get(col) or "").strip())
        ]

    log.info(f"Loaded {len(urls):,} valid LinkedIn URLs")
    return urls


def write_csv(results: list[dict], path: str):
    fields = ["url", "slug", "status", "mode", "http_code", "name", "details", "checked_at"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(results)
    log.info(f"Saved → {path}")


def write_json(results: list[dict], path: str):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    log.info(f"Saved → {path}")


def print_summary(results: list[dict], mode: str, elapsed: float):
    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1

    total = len(results)
    print("\n" + "=" * 58)
    print(f"  📊  LinkedIn Profile Checker — Summary  [{mode.upper()} mode]")
    print("=" * 58)
    print(f"  Total checked:              {total:>8,}")
    print(f"  ✅ VALID:                   {counts.get('VALID', 0):>8,}")
    print(f"  ❌ INVALID:                 {counts.get('INVALID', 0):>8,}", end="")
    print("  (conclusive)" if mode == "voyager" else "")
    print(f"  🔒 PRIVATE_OR_NOT_FOUND:    {counts.get('PRIVATE_OR_NOT_FOUND', 0):>8,}", end="")
    if mode == "oembed":
        print("  ⚠️  ambiguous — add cookies for accuracy")
    else:
        print()
    print(f"  ❓ UNKNOWN:                 {counts.get('UNKNOWN', 0):>8,}")
    print(f"  ⏳ RATE_LIMITED:            {counts.get('RATE_LIMITED', 0):>8,}")
    print(f"  ☠️  COOKIE_DEAD:             {counts.get('COOKIE_DEAD', 0):>8,}")
    print(f"\n  Time elapsed:    {elapsed:.1f}s")
    if total > 0:
        print(f"  Avg per profile: {elapsed / total:.2f}s")
    if mode == "oembed":
        print(
            "\n  ⚠️  Running in cookieless mode. PRIVATE_OR_NOT_FOUND results\n"
            "     are ambiguous. Add cookies to cookies/ for accurate results."
        )
    print("=" * 58 + "\n")


def main():
    parser = argparse.ArgumentParser(
        description="LinkedIn Profile Validity Checker",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Modes (auto-selected):
  Voyager (accurate)   — requires cookie JSON files in cookies/
  Oembed  (fallback)   — cookieless, but cannot distinguish private from deleted

Examples:
  python cli.py --url https://www.linkedin.com/in/williamhgates
  python cli.py --url https://linkedin.com/in/someone --json
  python cli.py --csv profiles.csv
  python cli.py --csv profiles.csv --output results/checked.csv
  python cli.py --csv profiles.csv --format json --quiet
        """,
    )

    grp = parser.add_mutually_exclusive_group(required=True)
    grp.add_argument("--url", "-u", metavar="URL", help="Single LinkedIn profile URL")
    grp.add_argument("--csv", "-c", metavar="FILE", help="CSV file with LinkedIn URLs")

    parser.add_argument("--output", "-o", metavar="FILE", help="Output file path")
    parser.add_argument("--format", "-f", choices=["csv", "json"], default="csv")
    parser.add_argument("--json", action="store_true", help="Shorthand for --format json")
    parser.add_argument("--quiet", "-q", action="store_true")

    args   = parser.parse_args()
    fmt    = "json" if args.json else args.format
    total_ = [0]

    # ── Single URL ───────────────────────────────────────────────────────────────
    if args.url:
        result = check_single(args.url)
        d      = result.to_dict()

        if fmt == "json":
            print(json.dumps(d, indent=2))
        else:
            emoji = STATUS_EMOJI.get(result.status, "?")
            print(f"\n  {emoji}  {result.slug}")
            print(f"     Status:    {result.status.value}")
            print(f"     Mode:      {result.mode}")
            print(f"     HTTP:      {result.http_code}")
            if result.name:
                print(f"     Name:      {result.name}")
            if result.details:
                print(f"     Details:   {result.details}")
            print(f"     Checked:   {result.checked_at}\n")

        sys.exit(0 if result.status == ProfileStatus.VALID else 1)

    # ── CSV batch ────────────────────────────────────────────────────────────────
    urls = load_urls_from_csv(args.csv)
    if not urls:
        log.error("No valid LinkedIn URLs found.")
        sys.exit(1)

    total_[0] = len(urls)
    checked   = [0]

    def on_progress(result):
        checked[0] += 1
        if not args.quiet:
            emoji  = STATUS_EMOJI.get(result.status, "?")
            w      = len(str(total_[0]))
            detail = f" — {result.name or result.details or ''}"
            print(f"  {emoji} [{checked[0]:>{w}}/{total_[0]}]  {result.slug:<42} {result.status.value}{detail}")

    start   = time.perf_counter()
    results, mode = check_batch(urls, on_progress=on_progress)
    elapsed = time.perf_counter() - start

    print_summary(results, mode, elapsed)

    if args.output:
        out = args.output
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    else:
        ts  = datetime.now().strftime("%Y%m%d_%H%M%S")
        out = os.path.join(DEFAULT_OUTPUT_DIR, f"results_{ts}.{fmt}")

    if fmt == "json":
        write_json(results, out)
    else:
        write_csv(results, out)


if __name__ == "__main__":
    main()
