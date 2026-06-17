#!/usr/bin/env python3
"""
Scrape the exhibitor list from a CPHI / Informa "exhibitors.cphi.com" catalog.

Target by default: https://exhibitors.cphi.com/cpch26/  (CPHI & PMEC China 2026)

How the site works (discovered by inspecting the live page)
-----------------------------------------------------------
1. The catalog HTML page sits behind a Cloudflare "managed challenge", so a plain
   requests/urllib GET returns an HTTP 403 "Just a moment..." page. A real browser
   engine is required to pass the challenge -> we use Playwright (headless Chromium).

2. The listing is filtered client-side with an A-Z "character filter". Clicking each
   letter renders that letter's companies; every rendered company exposes
   `data-companyid` + `data-companyname` and triggers a request for a per-company
   JSON file. We iterate every letter and collect the full set of company ids.

3. Each company's full record lives at a deterministic JSON URL built from its id.
   These files are NOT behind Cloudflare, so we fetch them with plain `requests`.
       id 241499  ->  /46/company/24/14/99/search241499-597_46.json
   (zero-pad the id to 6 digits, split into three 2-digit groups for the path.)

Output: exhibitors.csv and exhibitors.json next to this script.

Usage
-----
    pip install playwright requests
    python -m playwright install chromium
    python cphi_scraper.py                      # default cpch26 event
    python cphi_scraper.py --slug cpww26        # another CPHI event
    python cphi_scraper.py --headful            # watch the browser work
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
BASE = "https://exhibitors.cphi.com"
SITE = "46"          # Informa "site" id used in the JSON paths (constant for cphi)
EVENT_ID = "597"     # event id for cpch26; overridden automatically if detected
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)
# Fields we keep from each per-company JSON record, in CSV column order.
FIELDS = [
    "companyid", "title", "country", "isocode", "zone", "categories",
    "companyTypes", "newexhibitor", "featured", "tier", "founded",
    "noOfYears", "link", "logo",
]


def company_json_url(company_id: str | int, event_id: str) -> str:
    """Build the per-company JSON URL from a numeric company id.

    241499 -> https://exhibitors.cphi.com/46/company/24/14/99/search241499-597_46.json
    """
    cid = str(company_id)
    padded = cid.zfill(6)
    a, b, c = padded[0:2], padded[2:4], padded[4:6]
    return f"{BASE}/{SITE}/company/{a}/{b}/{c}/search{cid}-{event_id}_{SITE}.json?v=21"


# ---------------------------------------------------------------------------
# Step 1 - enumerate every company id by driving the catalog in a real browser
# ---------------------------------------------------------------------------
def enumerate_company_ids(slug: str, headful: bool) -> tuple[set[str], str]:
    """Return (set_of_company_ids, detected_event_id) by browsing the catalog."""
    url = f"{BASE}/{slug}/"
    found: set[str] = set()
    detected_event_id = EVENT_ID

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headful)
        ctx = browser.new_context(
            user_agent=USER_AGENT, viewport={"width": 1366, "height": 900}
        )
        page = ctx.new_page()

        # Every per-company JSON request contains the company id -> capture them all.
        id_re = re.compile(r"/company/\d\d/\d\d/\d\d/search(\d+)-(\d+)_")

        def on_response(resp):
            m = id_re.search(resp.url)
            if m:
                found.add(m.group(1))

        page.on("response", on_response)

        print(f"[1/3] Opening {url} (passing Cloudflare challenge)...")
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)

        # Wait for the Cloudflare interstitial ("Just a moment...") to clear.
        for _ in range(40):
            page.wait_for_timeout(1000)
            if "moment" not in (page.title() or "").lower():
                break
        else:
            print("    ! Cloudflare challenge did not clear in time.", file=sys.stderr)

        page.wait_for_timeout(4000)  # let the initial listing render

        # Try to detect the real event id from the page (keeps the script generic).
        try:
            html = page.content()
            m = re.search(r'eventid["\' =]+(\d+)', html, re.I)
            if m:
                detected_event_id = m.group(1)
        except Exception:
            pass

        def harvest_dom():
            for cid in page.eval_on_selector_all(
                "[data-companyid]",
                "els => els.map(e => e.getAttribute('data-companyid'))",
            ):
                if cid and cid.isdigit():
                    found.add(cid)

        harvest_dom()
        print(f"    initial listing: {len(found)} ids")

        # Iterate the A-Z (and #/0-9) character filter; each letter loads its group.
        letters = page.query_selector_all(".ed-companyLetter")
        labels = [(l.inner_text() or "").strip() for l in letters]
        print(f"[2/3] Browsing {len(labels)} filter letters: {' '.join(labels)}")

        for label in labels:
            if not label:
                continue
            try:
                # Re-find the element each time (DOM is re-rendered on click).
                el = page.query_selector(
                    f"xpath=//*[contains(@class,'ed-companyLetter')]"
                    f"[normalize-space(text())='{label}']"
                )
                if el is None:
                    continue
                el.click()
            except Exception as exc:
                print(f"    ! could not click '{label}': {exc}", file=sys.stderr)
                continue

            # Wait for that letter's companies to load (per-company JSON requests).
            before = len(found)
            for _ in range(15):
                page.wait_for_timeout(800)
                harvest_dom()
                if len(found) > before:
                    # keep waiting a bit more in case more are still streaming in
                    before = len(found)
            print(f"    '{label}': total unique ids so far = {len(found)}")

        browser.close()

    return found, detected_event_id


# ---------------------------------------------------------------------------
# Step 2 - fetch each company's full JSON record (plain HTTP, threaded)
# ---------------------------------------------------------------------------
def fetch_company(session: requests.Session, cid: str, event_id: str) -> dict | None:
    url = company_json_url(cid, event_id)
    for attempt in range(3):
        try:
            r = session.get(url, timeout=20)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            result = r.json().get("result", {})
            if not result:
                return None
            row = {f: result.get(f, "") for f in FIELDS}
            row["companyid"] = result.get("companyid", cid)
            return row
        except Exception:
            time.sleep(1.5 * (attempt + 1))
    print(f"    ! failed to fetch company {cid}", file=sys.stderr)
    return None


def fetch_all(ids: set[str], event_id: str, workers: int = 12) -> list[dict]:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Referer": f"{BASE}/"})
    rows: list[dict] = []
    total = len(ids)
    print(f"[3/3] Fetching detail for {total} companies...")
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(fetch_company, session, cid, event_id): cid for cid in ids}
        for i, fut in enumerate(as_completed(futures), 1):
            row = fut.result()
            if row:
                rows.append(row)
            if i % 25 == 0 or i == total:
                print(f"    {i}/{total} fetched ({len(rows)} valid)")
    rows.sort(key=lambda r: (str(r.get("title") or "")).lower())
    return rows


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def save(rows: list[dict], out_dir: Path) -> None:
    csv_path = out_dir / "exhibitors.csv"
    json_path = out_dir / "exhibitors.json"

    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    with json_path.open("w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)

    print(f"\nDone. {len(rows)} exhibitors written to:")
    print(f"  {csv_path}")
    print(f"  {json_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape CPHI exhibitor list.")
    parser.add_argument("--slug", default="cpch26",
                        help="Event slug in the URL, e.g. cpch26 (default) or cpww26.")
    parser.add_argument("--headful", action="store_true",
                        help="Show the browser window instead of running headless.")
    parser.add_argument("--out", default=".", help="Output directory.")
    parser.add_argument("--workers", type=int, default=12,
                        help="Parallel detail-fetch workers (default 12).")
    args = parser.parse_args()

    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    ids, event_id = enumerate_company_ids(args.slug, args.headful)
    if not ids:
        print("No exhibitor ids found - the site layout may have changed.", file=sys.stderr)
        sys.exit(1)

    rows = fetch_all(ids, event_id, workers=args.workers)
    save(rows, out_dir)


if __name__ == "__main__":
    main()
