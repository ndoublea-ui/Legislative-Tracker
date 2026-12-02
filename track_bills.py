#!/usr/bin/env python3
"""Track foreign policy legislation from Congress.gov in a Notion database.

What this script does
---------------------
1. Asks the Congress.gov API for every bill and resolution in the 119th
   Congress that was updated since START_DATE (default 2026-01-01).
2. Keeps the ones that:
     a. mention a keyword (default: "foreign affairs", "foreign policy",
        "foreign relations") in the title, in the latest action, or in the name
        of a committee the bill was referred to (for example the House
        Foreign Affairs Committee), AND
     b. had a congressional action on or after START_DATE. This keeps every
        bill introduced in 2026, plus older bills (say, introduced in 2025)
        that were acted on in 2026.
3. Adds each match to your Notion database, skipping bill numbers that are
   already there. (With --dry-run it only prints the matches.)

Secrets are read from environment variables, never from the code:
    CONGRESS_API_KEY    your Congress.gov API key
    NOTION_TOKEN        your Notion integration token
    NOTION_DATABASE_ID  the ID of your Notion database (not secret, but needed)

Only the "requests" library is used (everything else is the Python standard
library).
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
import traceback
from datetime import date

import requests

# --------------------------------------------------------------------------
# Settings you might want to change
# --------------------------------------------------------------------------
CONGRESS = 119
DEFAULT_KEYWORDS = "foreign affairs, foreign policy, foreign relations"
DEFAULT_START_DATE = "2026-01-01"

CONGRESS_BASE = os.environ.get("CONGRESS_API_BASE", "https://api.congress.gov/v3")
NOTION_BASE = os.environ.get("NOTION_API_BASE", "https://api.notion.com/v1")
NOTION_VERSION = "2022-06-28"

PAGE_SIZE = 250          # the most Congress.gov returns per page
MAX_PAGES = 600          # safety stop so a bug can never loop forever
NOTION_PAUSE = 0.4       # seconds between Notion writes (Notion allows ~3/second)

# Notion columns the script needs: column name -> allowed Notion column type(s)
EXPECTED_COLUMNS = {
    "Bill No.": ("rich_text",),
    "Title": ("title",),
    "Date": ("date",),
    "Latest Action": ("rich_text",),
    "Status": ("multi_select",),
    "Link": ("rich_text", "url"),
}

# Congress.gov bill type -> (how it is written, how it appears in Congress.gov URLs)
BILL_TYPES = {
    "HR": ("H.R.", "house-bill"),
    "S": ("S.", "senate-bill"),
    "HJRES": ("H.J.Res.", "house-joint-resolution"),
    "SJRES": ("S.J.Res.", "senate-joint-resolution"),
    "HCONRES": ("H.Con.Res.", "house-concurrent-resolution"),
    "SCONRES": ("S.Con.Res.", "senate-concurrent-resolution"),
    "HRES": ("H.Res.", "house-resolution"),
    "SRES": ("S.Res.", "senate-resolution"),
}

STATUS_ORDER = [
    "Introduced",
    "In Committee",
    "Failed",
    "Passed House",
    "Passed Senate",
    "To President",
    "Became Law",
]

# Filled in at start-up so secrets can be hidden from any error text.
_SECRETS: list[str] = []


# --------------------------------------------------------------------------
# Friendly errors
# --------------------------------------------------------------------------
class FriendlyError(Exception):
    """An error whose message is written for a human, not a programmer."""


def scrub(text: str) -> str:
    """Hide secret values in text before printing it."""
    for secret in _SECRETS:
        if secret and len(secret) > 3:
            text = text.replace(secret, "***")
    return text


def log(message: str = "") -> None:
    print(scrub(message), flush=True)


def report_error(message: str) -> None:
    message = scrub(message)
    print(f"\nERROR: {message}\n", file=sys.stderr, flush=True)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        one_line = message.replace("%", "%25").replace("\r", "").replace("\n", "%0A")
        print(f"::error title=Foreign policy tracker failed::{one_line}", flush=True)


def write_summary(markdown: str) -> None:
    """Show a small report on the GitHub Actions run page."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(scrub(markdown) + "\n")


# --------------------------------------------------------------------------
# Reading the settings
# --------------------------------------------------------------------------
def need_env(name: str, where_to_get_it: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise FriendlyError(
            f"The setting {name} is empty or missing.\n"
            f"  {where_to_get_it}\n"
            "  On GitHub, add it under: your repository > Settings > Secrets and "
            "variables > Actions. The name must match exactly (capital letters, "
            "underscores). If you are running the script on your own computer, "
            f"set it first, for example:  export {name}=your-value-here"
        )
    return value


def parse_keywords(raw: str) -> list[str]:
    raw = (raw or "").strip() or DEFAULT_KEYWORDS
    keywords = [k.strip().lower() for k in re.split(r"[,\n;]", raw) if k.strip()]
    if not keywords:
        raise FriendlyError(
            "No keywords were given. Type them separated by commas, "
            'for example: foreign affairs, foreign policy, foreign relations'
        )
    return keywords


def parse_start_date(raw: str) -> str:
    raw = (raw or "").strip() or DEFAULT_START_DATE
    try:
        date.fromisoformat(raw)
    except ValueError:
        raise FriendlyError(
            f'The start date "{raw}" is not a valid date. '
            "Write it as YYYY-MM-DD, for example 2026-01-01."
        ) from None
    return raw


def parse_database_id(raw: str) -> str:
    """Accept a plain ID, an ID with dashes, or a whole Notion link."""
    match = re.search(
        r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}",
        raw,
    )
    if not match:
        raise FriendlyError(
            "NOTION_DATABASE_ID does not look like a Notion database ID.\n"
            "  Open your database in Notion as a full page and copy its link. "
            "The ID is the 32-letter-and-number code right before the '?v=' part "
            "of the link. You can paste either the code or the whole link."
        )
    return match.group(0).replace("-", "")


# --------------------------------------------------------------------------
# Talking to the web (with automatic retries)
# --------------------------------------------------------------------------
def send(session, method, url, service, params=None, json_body=None, tries=5):
    """Send a request. Retry on timeouts, rate limits, and server hiccups."""
    last_problem = ""
    for attempt in range(1, tries + 1):
        try:
            response = session.request(
                method, url, params=params, json=json_body, timeout=60
            )
        except requests.exceptions.Timeout:
            last_problem = f"{service} took too long to answer."
        except requests.exceptions.ConnectionError:
            last_problem = (
                f"Could not connect to {service}. The internet connection may be "
                "down, or the service may be having problems."
            )
        else:
            if response.status_code not in (429, 500, 502, 503, 504):
                return response
            last_problem = (
                f"{service} answered with HTTP {response.status_code} "
                "(too many requests or a temporary problem)."
            )
            retry_after = response.headers.get("Retry-After", "")
            if retry_after.isdigit():
                time.sleep(min(int(retry_after), 120))
                continue
        if attempt < tries:
            wait = 2 ** attempt
            log(f"  {last_problem} Waiting {wait}s and trying again ({attempt}/{tries - 1})...")
            time.sleep(wait)
    extra = ""
    if "too many requests" in last_problem:
        extra = (
            " Congress.gov allows 5,000 requests per hour per key; "
            "wait an hour and run again."
        )
    raise FriendlyError(f"{last_problem} Gave up after {tries} tries.{extra}")


def short_body(response) -> str:
    return scrub(response.text.strip().replace("\n", " ")[:300])


# --------------------------------------------------------------------------
# Congress.gov
# --------------------------------------------------------------------------
def make_congress_session(api_key: str) -> requests.Session:
    session = requests.Session()
    # The key travels in a header (not the web address) so it can never leak
    # into an error message that shows the address.
    session.headers.update({"X-Api-Key": api_key, "Accept": "application/json"})
    return session


def congress_get(session, path: str, params: dict | None = None) -> dict:
    query = {"format": "json"}
    query.update(params or {})
    response = send(session, "GET", CONGRESS_BASE + path, "Congress.gov", params=query)
    if response.status_code == 200:
        try:
            return response.json()
        except ValueError:
            raise FriendlyError(
                f"Congress.gov sent back something that is not JSON for {path}. "
                "Try again later."
            ) from None
    code = response.status_code
    if code in (401, 403):
        raise FriendlyError(
            f"Congress.gov rejected your API key (HTTP {code}).\n"
            "  Check that the GitHub secret CONGRESS_API_KEY holds your key exactly "
            "as it was emailed to you, with no spaces or quotation marks.\n"
            "  You can request a free key at https://api.congress.gov/sign-up/"
        )
    if code == 404:
        raise FriendlyError(
            f"Congress.gov could not find {path} (HTTP 404). "
            "If this keeps happening, the API may have changed."
        )
    raise FriendlyError(
        f"Congress.gov returned an error (HTTP {code}) for {path}: {short_body(response)}"
    )


def fetch_updated_bills(session, start: str) -> dict:
    """Every bill/resolution in this Congress updated since `start`."""
    bills: dict[tuple[str, str], dict] = {}
    offset = 0
    for _ in range(MAX_PAGES):
        data = congress_get(
            session,
            f"/bill/{CONGRESS}",
            {"fromDateTime": f"{start}T00:00:00Z", "limit": PAGE_SIZE, "offset": offset},
        )
        page = data.get("bills") or []
        total = (data.get("pagination") or {}).get("count", 0)
        for item in page:
            bill_type = str(item.get("type", "")).upper()
            number = str(item.get("number", ""))
            if not bill_type or not number:
                continue
            latest = item.get("latestAction") or {}
            bills[(bill_type, number)] = {
                "type": bill_type,
                "number": number,
                "title": item.get("title") or "",
                "latest_date": latest.get("actionDate") or "",
                "latest_text": latest.get("text") or "",
            }
        offset += len(page)
        log(f"  Read {min(offset, total)} of {total} updated bills...")
        if not page or offset >= total:
            return bills
    raise FriendlyError("Stopped early: the bill list was unexpectedly long (over 150,000).")


def find_keyword_committees(session, keywords: list[str]) -> list[tuple[str, str, str]]:
    """Committees of this Congress whose name contains a keyword."""
    found = []
    for chamber in ("house", "senate"):
        offset = 0
        for _ in range(MAX_PAGES):
            data = congress_get(
                session,
                f"/committee/{CONGRESS}/{chamber}",
                {"limit": PAGE_SIZE, "offset": offset},
            )
            items = data.get("committees") or []
            for committee in items:
                name = committee.get("name") or ""
                code = committee.get("systemCode")
                if code and any(k in name.lower() for k in keywords):
                    found.append((chamber, code, name))
            offset += len(items)
            total = (data.get("pagination") or {}).get("count", 0)
            if not items or offset >= total:
                break
    return found


def fetch_committee_bill_keys(session, chamber: str, code: str) -> set:
    """(type, number) of every bill of THIS Congress referred to a committee.

    Congress.gov lists a committee's bills across all Congresses, so we page
    through everything and keep only the 119th.
    """
    keys = set()
    offset = 0
    for page_number in range(1, MAX_PAGES + 1):
        data = congress_get(
            session,
            f"/committee/{chamber}/{code}/bills",
            {"limit": PAGE_SIZE, "offset": offset},
        )
        box = data.get("committee-bills") or data
        items = box.get("bills") or []
        for item in items:
            if str(item.get("congress")) == str(CONGRESS):
                keys.add((str(item.get("type", "")).upper(), str(item.get("number", ""))))
        offset += len(items)
        total = (data.get("pagination") or {}).get("count", 0)
        if page_number % 10 == 0:
            log(f"    ...read {min(offset, total)} of {total} entries")
        if not items or offset >= total:
            return keys
    raise FriendlyError(f"Committee {code} has an unexpectedly long bill list; stopped.")


def fetch_actions(session, bill_type: str, number: str) -> list[dict]:
    actions = []
    offset = 0
    for _ in range(MAX_PAGES):
        data = congress_get(
            session,
            f"/bill/{CONGRESS}/{bill_type.lower()}/{number}/actions",
            {"limit": PAGE_SIZE, "offset": offset},
        )
        page = data.get("actions") or []
        actions.extend(page)
        offset += len(page)
        total = (data.get("pagination") or {}).get("count", 0)
        if not page or offset >= total:
            break
    return actions


def fetch_introduced_date(session, bill_type: str, number: str) -> str:
    data = congress_get(session, f"/bill/{CONGRESS}/{bill_type.lower()}/{number}")
    return (data.get("bill") or {}).get("introducedDate") or ""


# --------------------------------------------------------------------------
# Matching and status
# --------------------------------------------------------------------------
def bill_label(bill_type: str, number: str) -> str:
    """Human-readable bill number, e.g. 'H.R. 1234'."""
    return f"{BILL_TYPES.get(bill_type, (bill_type + '.', ''))[0]} {number}"


def bill_key(label: str) -> str:
    """Spelling-proof version used to compare bill numbers: 'H.R. 12' -> 'hr12'."""
    return re.sub(r"[^a-z0-9]", "", label.lower())


def ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def bill_url(bill_type: str, number: str) -> str:
    slug = BILL_TYPES.get(bill_type, ("", bill_type.lower()))[1]
    return f"https://www.congress.gov/bill/{ordinal(CONGRESS)}-congress/{slug}/{number}"


def derive_status(bill_type: str, actions: list[dict]) -> list[str]:
    """Work out the Status tags from a bill's list of actions."""
    texts = [(a.get("text") or "").lower() for a in actions]
    dates = [a.get("actionDate") or "" for a in actions]

    def latest(pattern: str) -> str | None:
        hits = [d for t, d in zip(texts, dates) if re.search(pattern, t)]
        return max(hits) if hits else None

    passed = {}
    failed = {}
    for chamber in ("house", "senate"):
        passed[chamber] = latest(rf"(?<!not )agreed to in {chamber}|passed {chamber}\b")
        failed[chamber] = latest(
            rf"failed of passage[^:]* in {chamber}|not agreed to in {chamber}"
        )
    # "Received in the Senate" on a House bill means the House passed it (and vice versa).
    if not passed["house"] and bill_type.startswith("H"):
        if latest(r"received in the senate"):
            passed["house"] = latest(r"received in the senate")
    if not passed["senate"] and bill_type.startswith("S"):
        if latest(r"received in the house"):
            passed["senate"] = latest(r"received in the house")

    became_law = bool(latest(r"became (public|private) law|signed by president"))
    to_president = became_law or bool(
        latest(r"presented to president|cleared for white house")
    )
    vetoed = bool(latest(r"vetoed by president|pocket veto"))

    status = set()
    if became_law:
        status.add("Became Law")
    if to_president:
        status.add("To President")
    if to_president:  # a bill can only go to the President after both chambers pass it
        status.update({"Passed House", "Passed Senate"})
    if passed["house"]:
        status.add("Passed House")
    if passed["senate"]:
        status.add("Passed Senate")

    if not became_law:
        for chamber in ("house", "senate"):
            if failed[chamber] and (not passed[chamber] or failed[chamber] > passed[chamber]):
                status.add("Failed")
        if vetoed:
            status.add("Failed")

    if not status:
        status.add("In Committee" if any("referred to" in t for t in texts) else "Introduced")
    return [s for s in STATUS_ORDER if s in status]


# --------------------------------------------------------------------------
# Notion
# --------------------------------------------------------------------------
def make_notion_session(token: str) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        }
    )
    return session


def notion_call(session, method: str, path: str, body: dict | None = None) -> dict:
    response = send(session, method, NOTION_BASE + path, "Notion", json_body=body)
    if response.status_code == 200:
        return response.json()
    code = response.status_code
    try:
        details = response.json()
    except ValueError:
        details = {}
    message = scrub(str(details.get("message") or short_body(response)))
    if code == 401:
        raise FriendlyError(
            "Notion rejected your token (HTTP 401).\n"
            "  Check that the GitHub secret NOTION_TOKEN holds the full "
            '"Internal Integration Secret" from notion.so/profile/integrations '
            "(it starts with ntn_ or secret_), with no spaces or quotation marks."
        )
    if code == 404:
        raise FriendlyError(
            "Notion could not find your database, or your integration has no access to it.\n"
            "  1. Open the database in Notion as a full page.\n"
            "  2. Click the ... menu in the top right > Connections > add your integration.\n"
            "  3. Make sure NOTION_DATABASE_ID is the ID of that database."
        )
    if code == 403:
        raise FriendlyError(
            "Your Notion integration is not allowed to do that (HTTP 403).\n"
            "  In notion.so/profile/integrations, open your integration and turn on "
            '"Read content", "Insert content" and "Update content".'
        )
    raise FriendlyError(f"Notion returned an error (HTTP {code}): {message}")


def check_notion_columns(session, database_id: str) -> None:
    database = notion_call(session, "GET", f"/databases/{database_id}")
    columns = database.get("properties") or {}
    problems = []
    for name, allowed in EXPECTED_COLUMNS.items():
        if name not in columns:
            problems.append(f'- There is no column named exactly "{name}".')
        elif columns[name].get("type") not in allowed:
            wanted = " or ".join(allowed).replace("_", "-")
            actual = str(columns[name].get("type")).replace("_", "-")
            problems.append(f'- Column "{name}" is type "{actual}" but should be "{wanted}".')
    if problems:
        found = ", ".join(f'"{c}"' for c in columns) or "(none)"
        raise FriendlyError(
            "Your Notion database does not match what the script expects:\n  "
            + "\n  ".join(problems)
            + f"\n  Columns found: {found}\n"
            "  Fix the column names/types in Notion (spelling and capitals must match)."
        )


def fetch_existing_bill_keys(session, database_id: str) -> set:
    """Bill numbers already in the database, in comparable form."""
    existing = set()
    cursor = None
    for _ in range(MAX_PAGES):
        body = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        data = notion_call(session, "POST", f"/databases/{database_id}/query", body)
        for page in data.get("results", []):
            parts = page["properties"]["Bill No."].get("rich_text") or []
            text = "".join(p.get("plain_text", "") for p in parts)
            if text.strip():
                existing.add(bill_key(text))
        if not data.get("has_more"):
            return existing
        cursor = data.get("next_cursor")
    raise FriendlyError("The Notion database is unexpectedly large; stopped reading it.")


def text_value(content: str, link: str | None = None) -> list[dict]:
    content = content[:2000]  # Notion's limit for one piece of text
    piece = {"type": "text", "text": {"content": content}}
    if link:
        piece["text"]["link"] = {"url": link}
    return [piece]


def create_notion_page(session, database_id, link_type, bill) -> None:
    properties = {
        "Bill No.": {"rich_text": text_value(bill["label"])},
        "Title": {"title": text_value(bill["title"] or bill["label"])},
        "Latest Action": {
            "rich_text": text_value(f"{bill['latest_date']}: {bill['latest_text']}".strip(": "))
        },
        "Status": {"multi_select": [{"name": s} for s in bill["status"]]},
    }
    if bill["introduced"]:
        properties["Date"] = {"date": {"start": bill["introduced"]}}
    if link_type == "url":
        properties["Link"] = {"url": bill["url"]}
    else:
        properties["Link"] = {"rich_text": text_value(bill["url"], link=bill["url"])}
    notion_call(
        session,
        "POST",
        "/pages",
        {"parent": {"database_id": database_id}, "properties": properties},
    )


# --------------------------------------------------------------------------
# The main job
# --------------------------------------------------------------------------
def find_matches(cg, keywords: list[str], start: str) -> list[dict]:
    log(f"Step 1: reading bills in the {ordinal(CONGRESS)} Congress updated since {start}...")
    updated = fetch_updated_bills(cg, start)
    log(f"  {len(updated)} bills and resolutions were updated.")

    # Keep only bills Congress acted on during the window. Bills introduced in
    # 2026 always qualify; so do older bills with a 2026 action.
    acted = {k: b for k, b in updated.items() if b["latest_date"] >= start}
    log(f"  {len(acted)} of them had a congressional action on or after {start}.")

    log("Step 2: checking titles and latest actions for your keywords...")
    reasons: dict[tuple[str, str], list[str]] = {}
    for key, bill in acted.items():
        for place, text in (("title", bill["title"]), ("latest action", bill["latest_text"])):
            for word in keywords:
                if word in text.lower():
                    reasons.setdefault(key, []).append(f'"{word}" in {place}')
    log(f"  {len(reasons)} matches so far.")

    log("Step 3: checking committees whose names contain a keyword...")
    committees = find_keyword_committees(cg, keywords)
    if not committees:
        log("  No committee names contain your keywords; skipping this step.")
    for chamber, code, name in committees:
        log(f"  Reading bills referred to: {name} ({chamber})...")
        for key in fetch_committee_bill_keys(cg, chamber, code) & acted.keys():
            reasons.setdefault(key, []).append(f"referred to {name}")
    log(f"  {len(reasons)} matching bills in total.")

    matches = []
    for key, why in reasons.items():
        bill = dict(acted[key])
        bill["label"] = bill_label(*key)
        bill["url"] = bill_url(*key)
        bill["why"] = "; ".join(dict.fromkeys(why))  # remove repeats, keep order
        matches.append(bill)
    matches.sort(key=lambda b: b["latest_date"], reverse=True)
    return matches


def show_dry_run(matches: list[dict], keywords: list[str], start: str) -> None:
    log("")
    log(f"DRY RUN: {len(matches)} matching bills (nothing was written to Notion)")
    log("-" * 100)
    for bill in matches:
        log(f"{bill['label']:<14} {bill['latest_date']}  {bill['title'][:70]}")
        log(f"{'':<14} matched: {bill['why']}")
    log("-" * 100)

    lines = [
        "### Dry run: matching bills",
        f"Keywords: `{', '.join(keywords)}` | Acted on since: `{start}` | "
        f"**{len(matches)} matches** (nothing written to Notion)",
        "",
        "| Bill | Last action | Title | Matched |",
        "|---|---|---|---|",
    ]
    for bill in matches:
        title = bill["title"][:90].replace("|", "\\|")
        why = bill["why"].replace("|", "\\|")
        lines.append(f"| [{bill['label']}]({bill['url']}) | {bill['latest_date']} | {title} | {why} |")
    write_summary("\n".join(lines))


def run(args) -> None:
    keywords = parse_keywords(args.keywords)
    start = parse_start_date(args.start_date)

    congress_key = need_env(
        "CONGRESS_API_KEY",
        "Get a free key at https://api.congress.gov/sign-up/ (it is emailed to you).",
    )
    _SECRETS.append(congress_key)

    notion = None
    database_id = ""
    link_type = "rich_text"
    existing: set = set()
    if not args.dry_run:
        token = need_env(
            "NOTION_TOKEN",
            "Create an integration at https://www.notion.so/profile/integrations and "
            'copy its "Internal Integration Secret".',
        )
        _SECRETS.append(token)
        database_id = parse_database_id(
            need_env(
                "NOTION_DATABASE_ID",
                "Open your database in Notion and copy its link; the ID is the code before '?v='.",
            )
        )
        notion = make_notion_session(token)

    log(f"Keywords: {', '.join(keywords)}")
    log(f"Start date: {start}")
    log(f"Mode: {'DRY RUN (no writes to Notion)' if args.dry_run else 'live'}")
    log("")

    if notion:
        log("Checking your Notion database first...")
        check_notion_columns(notion, database_id)
        schema = notion_call(notion, "GET", f"/databases/{database_id}")["properties"]
        link_type = schema["Link"]["type"]
        existing = fetch_existing_bill_keys(notion, database_id)
        log(f"  Notion looks good. {len(existing)} bills are already in it.\n")

    cg = make_congress_session(congress_key)
    matches = find_matches(cg, keywords, start)

    if args.dry_run:
        show_dry_run(matches, keywords, start)
        return

    new = [m for m in matches if bill_key(m["label"]) not in existing]
    log(f"\n{len(matches)} matches, {len(matches) - len(new)} already in Notion, {len(new)} new.")

    added = []
    for index, bill in enumerate(new, start=1):
        key = (bill["type"], bill["number"])
        bill["introduced"] = fetch_introduced_date(cg, *key)
        bill["status"] = derive_status(bill["type"], fetch_actions(cg, *key))
        create_notion_page(notion, database_id, link_type, bill)
        added.append(bill)
        log(f"  [{index}/{len(new)}] Added {bill['label']} ({', '.join(bill['status'])})")
        time.sleep(NOTION_PAUSE)

    log(f"\nDone. Added {len(added)} new bills to Notion.")
    lines = [
        "### Foreign policy tracker",
        f"**{len(matches)}** matching bills, **{len(added)}** added to Notion, "
        f"{len(matches) - len(new)} already there.",
    ]
    lines += [f"- [{b['label']}]({b['url']}): {b['title'][:100]}" for b in added]
    write_summary("\n".join(lines))


def parse_args(argv=None):
    env_dry = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--keywords", default=os.environ.get("KEYWORDS", ""),
                        help="comma-separated keywords (default: %s)" % DEFAULT_KEYWORDS)
    parser.add_argument("--start-date", default=os.environ.get("START_DATE", ""),
                        help="YYYY-MM-DD (default: %s)" % DEFAULT_START_DATE)
    parser.add_argument("--dry-run", action="store_true", default=env_dry,
                        help="only list matches; do not write to Notion")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        run(args)
    except FriendlyError as error:
        report_error(str(error))
        return 1
    except Exception as error:  # a bug, not a user mistake
        report_error(
            f"Something unexpected went wrong ({type(error).__name__}): {error}\n"
            "  This is probably a bug in the script. Technical details:\n"
            + traceback.format_exc()
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
