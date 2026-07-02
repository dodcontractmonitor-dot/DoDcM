#!/usr/bin/env python3
"""
DoD Contract Monitor
---------------------
Checks USASpending.gov's public API for newly SIGNED Department of Defense
contract awards (not just modifications to existing ones) and emails you
whenever new ones show up, via Gmail SMTP.

Designed to run on a schedule (e.g. GitHub Actions, cron) with a small JSON
state file to remember which awards have already been alerted on.

Environment variables:
  GMAIL_ADDRESS        The Gmail address to send FROM, e.g. you@gmail.com     (required to email)
  GMAIL_APP_PASSWORD   16-character Gmail App Password (needs 2FA enabled)    (required to email)
  EMAIL_TO             Where to send the alert, e.g. you@example.com          (required to email)
  MIN_AWARD_AMOUNT     Only alert on awards >= this $ amount (default: 1000000)
  LOOKBACK_HOURS       How far back each check looks, for overlap safety (default: 26)
  STATE_FILE           Path to the JSON file tracking already-seen awards (default: seen_awards.json)
  SEND_EMAIL           Set to "false" to dry-run (print only, no real email) (default: "true")
"""

import json
import os
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText

import requests

API_URL = "https://api.usaspending.gov/api/v2/search/spending_by_award/"

FIELDS = [
    "Award ID",
    "Recipient Name",
    "Award Amount",
    "Awarding Sub Agency",
    "Contract Award Type",
    "Description",
    "Start Date",
    "generated_internal_id",
]

# Contract award type codes: A=definitive contract, B=BPA call, C=purchase order, D=delivery order
CONTRACT_TYPE_CODES = ["A", "B", "C", "D"]

STATE_PRUNE_DAYS = 45  # keep the state file from growing forever


def get_env(name, default=None, required=False):
    value = os.environ.get(name, default)
    if required and not value:
        print(f"ERROR: missing required environment variable {name}", file=sys.stderr)
        sys.exit(1)
    return value


def load_state(path):
    if not os.path.exists(path):
        return {}, True  # empty state -> this is the first run
    with open(path, "r") as f:
        try:
            return json.load(f), False
        except json.JSONDecodeError:
            return {}, True


def save_state(path, state):
    with open(path, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)


def prune_state(state):
    cutoff = datetime.now(timezone.utc) - timedelta(days=STATE_PRUNE_DAYS)
    pruned = {}
    for award_id, first_seen in state.items():
        try:
            seen_dt = datetime.fromisoformat(first_seen)
        except ValueError:
            continue
        if seen_dt >= cutoff:
            pruned[award_id] = first_seen
    return pruned


def fetch_new_dod_awards(lookback_hours, min_amount):
    end_date = datetime.now(timezone.utc).date()
    start_date = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).date()

    filters = {
        "award_type_codes": CONTRACT_TYPE_CODES,
        "agencies": [
            {"type": "awarding", "tier": "toptier", "name": "Department of Defense"}
        ],
        "time_period": [
            {
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                # new_awards_only = brand-new contracts, not modifications to old ones
                "date_type": "new_awards_only",
            }
        ],
    }
    if min_amount:
        filters["award_amounts"] = [{"lower_bound": float(min_amount)}]

    results = []
    page = 1
    while True:
        body = {
            "filters": filters,
            "fields": FIELDS,
            "sort": "Award Amount",
            "order": "desc",
            "limit": 100,
            "page": page,
        }
        resp = requests.post(API_URL, json=body, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        page_results = data.get("results", [])
        results.extend(page_results)

        page_metadata = data.get("page_metadata", {})
        if not page_metadata.get("hasNext") or page >= 5:  # hard safety cap
            break
        page += 1

    return results


def format_amount(amount):
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return "unknown amount"
    if amount >= 1_000_000_000:
        return f"${amount / 1_000_000_000:.2f}B"
    if amount >= 1_000_000:
        return f"${amount / 1_000_000:.2f}M"
    if amount >= 1_000:
        return f"${amount / 1_000:.0f}K"
    return f"${amount:.0f}"


def build_email(new_awards):
    subject = f"{len(new_awards)} new DoD contract(s) signed"

    blocks = []
    for award in new_awards[:15]:
        recipient = award.get("Recipient Name") or "Unknown recipient"
        amount = format_amount(award.get("Award Amount"))
        sub_agency = award.get("Awarding Sub Agency") or "DoD"
        award_id = award.get("Award ID") or "N/A"
        award_type = award.get("Contract Award Type") or ""
        start_date = award.get("Start Date") or "unknown date"
        description = award.get("Description") or "(no description provided)"
        blocks.append(
            f"{recipient} — {amount} ({sub_agency})\n"
            f"  Award ID: {award_id}   Type: {award_type}   Date: {start_date}\n"
            f"  {description}"
        )

    remaining = len(new_awards) - 15
    if remaining > 0:
        blocks.append(f"...and {remaining} more. See USASpending.gov for the full list.")

    body = (
        f"{len(new_awards)} new DoD contract(s) since the last check:\n\n"
        + "\n\n".join(blocks)
        + "\n\nSearch these yourself: https://www.usaspending.gov/search"
    )
    return subject, body


def send_email(subject, body):
    gmail_address = get_env("GMAIL_ADDRESS", required=True)
    gmail_app_password = get_env("GMAIL_APP_PASSWORD", required=True)
    to_address = get_env("EMAIL_TO", required=True)

    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = gmail_address
    msg["To"] = to_address

    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as server:
            server.starttls()
            server.login(gmail_address, gmail_app_password)
            server.sendmail(gmail_address, [to_address], msg.as_string())
    except smtplib.SMTPException as e:
        print(f"ERROR sending email: {e}", file=sys.stderr)
        raise
    print("Email sent.")


def main():
    state_file = get_env("STATE_FILE", "seen_awards.json")
    min_amount = get_env("MIN_AWARD_AMOUNT", "1000000")
    lookback_hours = float(get_env("LOOKBACK_HOURS", "26"))
    send_email_enabled = get_env("SEND_EMAIL", "true").lower() != "false"

    state, first_run = load_state(state_file)

    print(f"Fetching DoD contract awards, min amount ${min_amount}, lookback {lookback_hours}h ...")
    awards = fetch_new_dod_awards(lookback_hours, min_amount)
    print(f"Fetched {len(awards)} awards in window.")

    now_iso = datetime.now(timezone.utc).isoformat()
    new_awards = []
    for award in awards:
        award_id = award.get("generated_internal_id")
        if not award_id:
            continue
        if award_id not in state:
            new_awards.append(award)
            state[award_id] = now_iso

    state = prune_state(state)
    save_state(state_file, state)

    if first_run:
        print(
            f"First run: seeded state with {len(awards)} existing awards. "
            "No email sent this run -- future runs will alert only on genuinely new awards."
        )
        return

    if not new_awards:
        print("No new awards since last check.")
        return

    subject, body = build_email(new_awards)
    print(f"New awards found. Subject: {subject}\n{body}")

    if send_email_enabled:
        send_email(subject, body)
    else:
        print("SEND_EMAIL is false -- skipping actual email send (dry run).")


if __name__ == "__main__":
    main()
