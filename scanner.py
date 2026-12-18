import json
import os
import random
import time
from datetime import datetime, timezone

import gspread
from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests
from google import genai
from google.oauth2.service_account import Credentials

# ---------------------------------------------------------------------------
# 1. Config & Environment Secrets (loaded from GitHub Actions Secrets)
# ---------------------------------------------------------------------------
SHEET_ID = os.environ["SHEET_ID"]
SERVICE_ACCOUNT_JSON = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

TAB_HEADERS = {
    "Players": ["Player ID", "Full Name", "Current Club", "Status", "Last Updated"],
    "Player Seasons": [
        "Player Name",
        "Club",
        "Season",
        "Raw Stats",
        "Source URL",
        "Verification",
        "Logged At",
    ],
    "Club History": ["Club", "Division", "Last Swept", "Players Found", "Notes"],
    "External Identities": ["Player Name", "Source", "External URL", "Linked At"],
    "Sources & Quarantine": [
        "Player Name",
        "Club",
        "Source URL",
        "Issue Type",
        "Gemini Triage",
        "Raw Data",
        "Logged At",
    ],
    "Scan Queue": [
        "Club",
        "Division",
        "Season",
        "Target URL",
        "Status",
        "Last Run",
        "Notes",
    ],
}


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


# ---------------------------------------------------------------------------
# 2. Google Sheets Connection
# ---------------------------------------------------------------------------
def get_spreadsheet():
    creds = Credentials.from_service_account_info(SERVICE_ACCOUNT_JSON, scopes=SCOPES)
    client = gspread.authorize(creds)
    return client.open_by_key(SHEET_ID)


def ensure_tabs(spreadsheet):
    existing = {ws.title: ws for ws in spreadsheet.worksheets()}
    tabs = {}
    for title, headers in TAB_HEADERS.items():
        if title in existing:
            ws = existing[title]
        else:
            ws = spreadsheet.add_worksheet(title=title, rows=500, cols=max(10, len(headers)))
        current_row_1 = ws.row_values(1)
        if not current_row_1:
            ws.update("A1", [headers])
        tabs[title] = ws
    return tabs


# ---------------------------------------------------------------------------
# 3. Polite FA Full-Time Fetcher (curl_cffi Chrome impersonation)
# ---------------------------------------------------------------------------
def fetch_html(url, delay_range=(2.0, 4.5)):
    time.sleep(random.uniform(*delay_range))
    resp = cffi_requests.get(
        url,
        impersonate="chrome",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-GB,en;q=0.9",
            "Referer": "https://fulltime.thefa.com/",
        },
        timeout=25,
    )
    if resp.status_code in (403, 429):
        raise RuntimeError(f"Blocked ({resp.status_code}) on {url}")
    resp.raise_for_status()
    return resp.text


def parse_fulltime_table(html, source_url):
    soup = BeautifulSoup(html, "html.parser")
    players = []

    for table in soup.find_all("table"):
        headers = [th.get_text(" ", strip=True).lower() for th in table.find_all("th")]
        if not headers:
            continue

        for tr in table.find_all("tr"):
            cells = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
            if len(cells) < 2 or cells == [h for h in headers]:
                continue

            name = cells[0]
            if not name or name.lower() in {"player", "name", "team"}:
                continue

            raw_stats = " | ".join(f"{headers[i] if i < len(headers) else f'col{i}'}: {cells[i]}" for i in range(1, len(cells)))
            players.append(
                {
                    "name": name,
                    "raw_stats": raw_stats,
                    "source_url": source_url,
                }
            )

    return players


# ---------------------------------------------------------------------------
# 4. Optional Gemini Triage for Unusual / Quarantined Rows
# ---------------------------------------------------------------------------
def triage_with_gemini(club, url, reason):
    if not GEMINI_API_KEY:
        return "Skipped (no GEMINI_API_KEY)"
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        prompt = (
            f"Briefly classify this non-league football scrape issue in 1 short sentence: "
            f"club={club}, url={url}, issue={reason}"
        )
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        return (response.text or "").strip()[:300]
    except Exception as exc:
        return f"Triage error: {exc}"[:300]


# ---------------------------------------------------------------------------
# 5. Queue Runner
# ---------------------------------------------------------------------------
def run_scanner():
    spreadsheet = get_spreadsheet()
    tabs = ensure_tabs(spreadsheet)

    queue_ws = tabs["Scan Queue"]
    rows = queue_ws.get_all_values()
    if len(rows) <= 1:
        print("Scan Queue is empty. Add club Target URLs to begin automated sweeps.")
        return

    timestamp = now_iso()
    players_to_add = []
    seasons_to_add = []
    history_to_add = []
    quarantine_to_add = []

    for row_idx in range(2, len(rows) + 1):
        row = rows[row_idx - 1]
        club = row[0].strip() if len(row) > 0 else ""
        division = row[1].strip() if len(row) > 1 else ""
        season = row[2].strip() if len(row) > 2 else ""
        target_url = row[3].strip() if len(row) > 3 else ""
        status = row[4].strip().upper() if len(row) > 4 else ""

        if status != "PENDING" or not target_url:
            continue

        print(f"Scanning {club or 'Unknown Club'} -> {target_url}")
        try:
            html = fetch_html(target_url)
            parsed = parse_fulltime_table(html, target_url)

            if not parsed:
                triage = triage_with_gemini(club, target_url, "Zero table rows parsed")
                quarantine_to_add.append(
                    ["", club, target_url, "EMPTY_PARSE", triage, html[:500], timestamp]
                )
                queue_ws.update(
                    f"E{row_idx}:G{row_idx}",
                    [["QUARANTINED", timestamp, "0 rows parsed; logged to quarantine"]],
                )
                continue

            for idx, item in enumerate(parsed, start=1):
                player_id = f"{club[:4].upper() or 'CLUB'}-{idx:03d}"
                players_to_add.append([player_id, item["name"], club, "Active", timestamp])
                seasons_to_add.append(
                    [
                        item["name"],
                        club,
                        season,
                        item["raw_stats"],
                        target_url,
                        "Parsed",
                        timestamp,
                    ]
                )

            history_to_add.append(
                [club, division, timestamp, len(parsed), f"OK ({season})"]
            )
            queue_ws.update(
                f"E{row_idx}:G{row_idx}",
                [["DONE", timestamp, f"Found {len(parsed)} rows"]],
            )

        except Exception as exc:
            msg = str(exc)[:250]
            print(f"Failed {club}: {msg}")
            new_status = "BLOCKED" if ("403" in msg or "429" in msg or "Blocked" in msg) else "ERROR"
            triage = triage_with_gemini(club, target_url, msg)
            quarantine_to_add.append(
                ["", club, target_url, new_status, triage, msg, timestamp]
            )
            queue_ws.update(
                f"E{row_idx}:G{row_idx}",
                [[new_status, timestamp, msg]],
            )

    if players_to_add:
        tabs["Players"].append_rows(players_to_add, value_input_option="USER_ENTERED")
    if seasons_to_add:
        tabs["Player Seasons"].append_rows(seasons_to_add, value_input_option="USER_ENTERED")
    if history_to_add:
        tabs["Club History"].append_rows(history_to_add, value_input_option="USER_ENTERED")
    if quarantine_to_add:
        tabs["Sources & Quarantine"].append_rows(
            quarantine_to_add, value_input_option="USER_ENTERED"
        )


if __name__ == "__main__":
    run_scanner()
