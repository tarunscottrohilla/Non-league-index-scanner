import json
import os
import random
import time
from datetime import datetime, timezone

import gspread
import requests
from bs4 import BeautifulSoup
from google import genai
from google.oauth2.service_account import Credentials

# ---------------------------------------------------------------------------
# 1. Config & Environment Secrets (loaded from GitHub Actions Secrets)
# ---------------------------------------------------------------------------
SHEET_ID = os.environ["SHEET_ID"]
SERVICE_ACCOUNT_JSON = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    )
}

BASE_DOMAIN = "https://fulltime.thefa.com"
NOW_ISO = lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


# ---------------------------------------------------------------------------
# 2. Connections (Google Sheets & Gemini API)
# ---------------------------------------------------------------------------
def get_workbook():
    creds = Credentials.from_service_account_info(SERVICE_ACCOUNT_JSON, scopes=SCOPES)
    gc = gspread.authorize(creds)
    return gc.open_by_key(SHEET_ID)


def get_gemini_client():
    return genai.Client(api_key=GEMINI_API_KEY)


def get_or_create_tab(wb, title, headers):
    try:
        ws = wb.worksheet(title)
    except gspread.WorksheetNotFound:
        ws = wb.add_worksheet(title=title, rows=1000, cols=max(len(headers), 12))
        ws.append_row(headers, value_input_option="USER_ENTERED")
    return ws


# ---------------------------------------------------------------------------
# 3. Polite FA Full-Time Fetcher (with block/anti-bot detection)
# ---------------------------------------------------------------------------
def fetch_html(url, delay_range=(2.0, 4.5)):
    time.sleep(random.uniform(*delay_range))
    resp = requests.get(url, headers=HEADERS, timeout=25)
    if resp.status_code in (403, 429):
        raise RuntimeError(f"Blocked ({resp.status_code}) on {url}")
    resp.raise_for_status()
    return resp.text


def parse_fulltime_table(html, source_url):
    """
    Deterministically extracts player rows + FA Full-Time anchor hrefs from a
    team-season or appearances table. Flags malformed/missing rows rather than
    guessing.
    """
    soup = BeautifulSoup(html, "html.parser")
    rows = []

    for table in soup.find_all("table"):
        for tr in table.find_all("tr"):
            cells = tr.find_all("td")
            if len(cells) < 2:
                continue

            link = tr.find("a", href=True)
            if not link:
                continue

            href = link["href"]
            if href.startswith("/"):
                href = BASE_DOMAIN + href

            player_name = link.get_text(" ", strip=True)
            if not player_name or len(player_name) < 3:
                continue

            stat_texts = [c.get_text(" ", strip=True) for c in cells]
            rows.append(
                {
                    "player_name": player_name,
                    "external_url": href,
                    "raw_cells": stat_texts,
                    "source_url": source_url,
                }
            )
    return rows


# ---------------------------------------------------------------------------
# 4. Deterministic QA Gate + Gemini Exception Triage
# ---------------------------------------------------------------------------
def ask_gemini_triage(client, player_name, existing_matches, raw_cells):
    """Called ONLY for ambiguous identities or stat conflicts."""
    prompt = (
        f"You are a football database QA reviewer for the SCFL.\n"
        f"Incoming player row: {player_name} | raw cells: {raw_cells}\n"
        f"Existing candidate matches: {existing_matches}\n\n"
        f"Return ONE short line in the format:\n"
        f"VERDICT: <MATCH_EXISTING | NEW_PLAYER | QUARANTINE> | REASON: <brief reason>"
    )
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
    )
    return (response.text or "").strip().replace("\n", " ")


# ---------------------------------------------------------------------------
# 5. Main Batch Runner (processes 1 queued club batch per run)
# ---------------------------------------------------------------------------
def main():
    wb = get_workbook()
    gemini = get_gemini_client()

    # Ensure the 6 core v2 tabs exist
    ws_players = get_or_create_tab(
        wb, "Players", ["Player ID", "Full Name", "Current Club", "Status", "Last Updated"]
    )
    ws_seasons = get_or_create_tab(
        wb,
        "Player Seasons",
        ["Player Name", "Club", "Season", "Raw Stats", "Source URL", "Verification", "Logged At"],
    )
    ws_clubs = get_or_create_tab(
        wb, "Club History", ["Club", "Division", "Last Swept", "Players Found", "Notes"]
    )
    ws_ext = get_or_create_tab(
        wb, "External Identities", ["Player Name", "Source", "External URL", "Linked At"]
    )
    ws_quarantine = get_or_create_tab(
        wb,
        "Sources & Quarantine",
        ["Player Name", "Club", "Source URL", "Issue Type", "Gemini Triage", "Raw Data", "Logged At"],
    )
    ws_queue = get_or_create_tab(
        wb, "Scan Queue", ["Club", "Division", "Season", "Target URL", "Status", "Last Run", "Notes"]
    )

    queue_rows = ws_queue.get_all_values()
    if len(queue_rows) <= 1:
        print("Scan Queue is empty. Add club Target URLs to begin automated sweeps.")
        return

    # Find first row whose Status (col index 4) is PENDING or blank
    target_row_idx = None
    target_row = None
    for idx, row in enumerate(queue_rows[1:], start=2):
        status = row[4].strip().upper() if len(row) > 4 else ""
        if status in ("", "PENDING"):
            target_row_idx = idx
            target_row = row
            break

    if target_row_idx is None:
        print("All queued SCFL club batches are currently complete.")
        return

    club = target_row[0].strip() if len(target_row) > 0 else "Unknown Club"
    division = target_row[1].strip() if len(target_row) > 1 else ""
    season = target_row[2].strip() if len(target_row) > 2 else "2026-27"
    target_url = target_row[3].strip() if len(target_row) > 3 else ""

    if not target_url:
        ws_queue.update(f"E{target_row_idx}:G{target_row_idx}", [["HOLD", NOW_ISO(), "Missing Target URL"]])
        print(f"Skipping {club}: Missing Target URL.")
        return

    print(f"Scanning {club} ({season}) -> {target_url}")

    # Load existing external URLs & player names into memory for fast matching
    existing_ext_urls = set(ws_ext.col_values(3)[1:])
    existing_names = ws_players.col_values(2)[1:]

    try:
        html = fetch_html(target_url)
        extracted = parse_fulltime_table(html, target_url)
    except Exception as exc:
        ws_queue.update(f"E{target_row_idx}:G{target_row_idx}", [["BLOCKED", NOW_ISO(), str(exc)[:180]]])
        print(f"Fetch failed for {club}: {exc}")
        return

    new_players = []
    new_seasons = []
    new_ext = []
    new_quarantine = []
    now = NOW_ISO()

    for item in extracted:
        name = item["player_name"]
        ext_url = item["external_url"]
        raw_str = " | ".join(item["raw_cells"])

        if ext_url in existing_ext_urls:
            # Deterministic exact-ID match
            new_seasons.append([name, club, season, raw_str, target_url, "Verified ID", now])
            continue

        # Check for possible same-name collision
        name_matches = [n for n in existing_names if n.lower() == name.lower()]
        if name_matches:
            triage = ask_gemini_triage(gemini, name, name_matches, item["raw_cells"])
            new_quarantine.append(
                [name, club, ext_url, "Name Collision", triage, raw_str, now]
            )
            continue

        # Clean new player
        new_players.append(["", name, club, "Active (Auto-Ingested)", now])
        new_ext.append([name, "FA Full-Time", ext_url, now])
        new_seasons.append([name, club, season, raw_str, target_url, "First Sweep", now])
        existing_ext_urls.add(ext_url)
        existing_names.append(name)

    # Batch writes (keeps us well under Google Sheets API per-minute limits)
    if new_players:
        ws_players.append_rows(new_players, value_input_option="USER_ENTERED")
    if new_ext:
        ws_ext.append_rows(new_ext, value_input_option="USER_ENTERED")
    if new_seasons:
        ws_seasons.append_rows(new_seasons, value_input_option="USER_ENTERED")
    if new_quarantine:
        ws_quarantine.append_rows(new_quarantine, value_input_option="USER_ENTERED")

    ws_clubs.append_row([club, division, now, len(extracted), f"Quarantined: {len(new_quarantine)}"])
    ws_queue.update(
        f"E{target_row_idx}:G{target_row_idx}",
        [["DONE", now, f"Found {len(extracted)}, Quarantined {len(new_quarantine)}"]],
    )
    print(f"Done: {club} | Extracted: {len(extracted)} | Quarantined: {len(new_quarantine)}")


if __name__ == "__main__":
    main()
