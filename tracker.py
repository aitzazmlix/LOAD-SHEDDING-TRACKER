import os
import re
import json
import time
import smtplib
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
import requests
from bs4 import BeautifulSoup

# Pakistan Standard Time (UTC+5)
PKT = timezone(timedelta(hours=5))
now = datetime.now(PKT)
today_str = now.strftime("%Y-%m-%d")
full_ts = now.strftime("%d-%b %I:%M %p")

FEEDER_CODE = "003607"
DIRECT_URL = "https://pitc.com.pk"
BASE_URL = "https://pitc.com.pk"

STATE_FILE = "state.json"
REPORT_HOURS = [6, 12, 21]  # 6:00 AM, 12:00 PM, 9:00 PM PKT

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Connection": "keep-alive",
    "Referer": "https://pitc.com.pk"
}


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {
        "current_status": "UNKNOWN",
        "events": [],
        "sent_slots": [],
        "active_outage": None
    }


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def fetch_page():
    session = requests.Session()
    last_err = None

    for attempt in range(3):
        try:
            resp = session.get(DIRECT_URL, headers=HEADERS, timeout=25)
            if FEEDER_CODE in resp.text and "Feeder Status" in resp.text:
                return resp.text

            resp = session.get(BASE_URL, headers=HEADERS, timeout=25)
            soup = BeautifulSoup(resp.text, "html.parser")
            token_input = soup.find("input", {"name": "_token"})
            payload = {"feeder_code": FEEDER_CODE}
            if token_input:
                payload["_token"] = token_input.get("value", "")
            resp = session.post(BASE_URL, data=payload, headers=HEADERS, timeout=25)
            return resp.text
        except Exception as e:
            last_err = e
            time.sleep(3)

    print(f"[{full_ts}] Warning: PITC unreachable ({last_err}). Skipping this check.")
    return None


def parse_status(html):
    soup = BeautifulSoup(html, "html.parser")
    full_text = " ".join(soup.get_text(" ", strip=True).split())

    status = "UNKNOWN"
    details = ""
    match = re.search(r"Feeder Status:\s*(ON|OFF)(.*?)(?:Net Metering|Category:|Sub Division:)", full_text, re.IGNORECASE)
    if match:
        status = match.group(1).upper()
        details = match.group(2).strip()

    hourly_actual = {}
    for row in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
        if len(cells) >= 9:
            if re.match(r"^\d{2}:00$", cells[0]):
                val = re.sub(r"[^\d]", "", cells[3])
                if val:
                    hourly_actual[cells[0]] = int(val)
            if re.match(r"^\d{2}:00$", cells[5]):
                val = re.sub(r"[^\d]", "", cells[7])
                if val:
                    hourly_actual[cells[5]] = int(val)

    return status, details, hourly_actual


def extract_off_datetime(details, fallback_dt):
    m = re.search(r"(\d{1,2}):(\d{2})(?::\d{2})?\s*(AM|PM)?", details, re.IGNORECASE)
    if not m:
        return fallback_dt
    hr = int(m.group(1))
    mn = int(m.group(2))
    ampm = m.group(3)
    if ampm:
        ampm = ampm.upper()
        if ampm == "PM" and hr != 12:
            hr += 12
        elif ampm == "AM" and hr == 12:
            hr = 0
    candidate = fallback_dt.replace(hour=hr, minute=mn, second=0, microsecond=0)
    if candidate > fallback_dt + timedelta(minutes=10):
        candidate -= timedelta(days=1)
    return candidate


def calculate_restored_time(off_dt, hourly_actual, fallback_on_dt):
    if not hourly_actual:
        return fallback_on_dt, None

    total_mins = 0
    cursor = off_dt.replace(minute=0, second=0, microsecond=0)
    end_hour = fallback_on_dt.replace(minute=0, second=0, microsecond=0)

    while cursor <= end_hour:
        hr_key = cursor.strftime("%H:00")
        mins_in_hour = hourly_actual.get(hr_key, 0)
        if cursor == off_dt.replace(minute=0, second=0, microsecond=0):
            max_possible = 60 - off_dt.minute
            mins_in_hour = min(mins_in_hour, max_possible)
        total_mins += mins_in_hour
        if mins_in_hour == 0 and cursor > off_dt:
            break
        cursor += timedelta(hours=1)

    if total_mins > 0:
        exact_on = off_dt + timedelta(minutes=total_mins)
        return exact_on, total_mins
    return fallback_on_dt, None


def send_email(subject, body):
    gmail_user = os.environ["GMAIL_USER"]
    gmail_pass = os.environ["GMAIL_APP_PASSWORD"]

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = gmail_user

    with smtplib.SMTP_SSL("://gmail.com", 465) as server:
        server.login(gmail_user, gmail_pass)
        server.send_message(msg)


def send_report(state, slot_label):
    lines = [
        f"Load Shedding Summary ({slot_label}) - Feeder {FEEDER_CODE} (KOTLA / Damar Wala)",
        f"Report Date: {today_str} | Current Status: {state['current_status']}",
        "=" * 60,
        "\n1. EXACT OUTAGE TIMELINE SINCE LAST REPORT:"
    ]
    if not state["events"]:
        lines.append("  - No completed outages recorded in this period.")
    else:
        for ev in state["events"]:
            lines.append(f"  - {ev}")

    if state.get("active_outage"):
        ao = state["active_outage"]
        lines.append(f"  - [ONGOING] Turned OFF at {ao['off_time_str']} ({ao['details']}) — still OFF")

    lines.append("\n2. TODAY'S HOURLY ACTUAL OUTAGE MINUTES (From PITC Table):")
    hourly = state.get("last_hourly_actual", {})
    if not hourly:
        lines.append("  - 0 minutes recorded in table.")
    else:
        for hr in sorted(hourly.keys()):
            lines.append(f"  - {hr} hour: {hourly[hr]} mins")

    send_email(
        subject=f"Load Shedding Report [{slot_label}] ({today_str}) - Feeder {FEEDER_CODE}",
        body="\n".join(lines)
    )


def main():
    state = load_state()

    html = fetch_page()
    if html:
        status, details, hourly_actual = parse_status(html)
        state["last_hourly_actual"] = hourly_actual

        if status == "OFF" and state["current_status"] != "OFF":
            off_dt = extract_off_datetime(details, now)
            state["active_outage"] = {
                "off_iso": off_dt.isoformat(),
                "off_time_str": off_dt.strftime("%I:%M %p"),
                "details": details if details else "No reason listed"
            }
            state["current_status"] = "OFF"

        elif status == "ON" and state["current_status"] == "OFF":
            ao = state.get("active_outage")
            if ao:
                off_dt = datetime.fromisoformat(ao["off_iso"])
                on_dt, duration = calculate_restored_time(off_dt, hourly_actual, now)
                on_str = on_dt.strftime("%I:%M %p")
                dur_text = f"{duration} mins" if duration else "exact mins pending"
                summary_line = (
                    f"OFF at {ao['off_time_str']} -> ON at {on_str} "
                    f"(Duration: {dur_text} | Reason: {ao['details']})"
                )
            else:
                summary_line = f"Turned ON around {now.strftime('%I:%M %p')}"

            state["events"].append(summary_line)
            state["active_outage"] = None
            state["current_status"] = "ON"

        elif status == "ON" and state["current_status"] == "UNKNOWN":
            state["current_status"] = "ON"

        print(f"[{full_ts}] Status: {status} | Details: {details}")

    # Send report at 6 AM, 12 PM, and 9 PM PKT even if a single fetch hiccuped
    if now.hour in REPORT_HOURS and now.minute < 20:
        slot_id = f"{today_str}_{now.hour}"
        if slot_id not in state.get("sent_slots", []):
            slot_label = now.strftime("%I:00 %p").lstrip("0")
            send_report(state, slot_label)
            state.setdefault("sent_slots", []).append(slot_id)
            state["sent_slots"] = state["sent_slots"][-10:]
            state["events"] = []

    save_state(state)


if __name__ == "__main__":
    main()
