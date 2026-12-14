"""Convert a Google Chat Takeout messages.json into an Excel file.

Usage:
    python msg_json_conv.py <path\\to\\messages.json or chat folder> [output.xlsx]

Works for DMs and Spaces (group chats). If no output path is given, the
.xlsx is saved next to the JSON file.
Columns: Date/Time (Pacific time), Time Difference (since previous message), Person, Message, Quoted
"""

import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

CHAT_GAP = timedelta(minutes=3)  # replies closer than this count as time spent chatting
# Google stores times in UTC; the Excel sheet shows them in this time zone.
# Handles daylight saving automatically (PDT -7 in summer, PST -8 in winter).
LOCAL_TZ = ZoneInfo("America/Los_Angeles")
DATE_FORMAT ="%A, %B %d, %Y at %I:%M:%S %p %Z"  # e.g. Sunday, September 14, 2025 at 7:01:36 PM UTC


def parse_date(raw):
    """Turn Google's date string into a real datetime (falls back to the raw text)."""
    if not raw:
        return ""
    try:
        return datetime.strptime(raw.replace(" ", " "), DATE_FORMAT)
    except ValueError:
        return raw


def get_when(msg):
    """When the message was sent. Edited messages have no created_date, so
    use the original version's date, then the edit date as a last resort."""
    raw = msg.get("created_date")
    if not raw:
        versions = msg.get("previous_message_versions") or [{}]
        raw = versions[0].get("created_date") or msg.get("updated_date", "")
    return parse_date(raw)


def to_local(utc_dt):
    """UTC datetime from Takeout -> local clock time (Excel can't store time zones)."""
    return utc_dt.replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ).replace(tzinfo=None)


def get_quoted(msg):
    """Return the quoted/replied-to message as 'Name: text', or '' if none."""
    quoted = msg.get("quoted_message_metadata")
    if not quoted:
        return ""
    if isinstance(quoted, dict):
        text = quoted.get("text", "")
        name = (quoted.get("creator") or {}).get("name", "")
        return f"{name}: {text}" if name else text
    return str(quoted)


def get_text(msg):
    """Message text, with a note for attachments that have no text."""
    text = msg.get("text", "")
    if not text and msg.get("attached_files"):
        names = [f.get("export_name", "file") for f in msg["attached_files"]]
        text = "[Attachment: " + ", ".join(names) + "]"
    if msg.get("message_state") == "DELETED":
        text = "[Deleted] " + text
    return text


def chat_name(json_path):
    """Space/group name from group_info.json next to messages.json, if there is one."""
    info = Path(json_path).with_name("group_info.json")
    try:
        with open(info, encoding="utf-8") as f:
            return json.load(f).get("name", "")
    except (OSError, ValueError):
        return ""


def sheet_title(name):
    """Excel sheet names: max 31 chars, none of []:*?/\\ ."""
    clean = "".join("_" if c in '[]:*?/\\' else c for c in name).strip()
    return clean[:31] or "Messages"


def format_gap(delta):
    """Time since the previous message, e.g. '2d 3h 15m 4s'."""
    total = int(delta.total_seconds())
    sign = "-" if total < 0 else ""
    total = abs(total)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if seconds or not parts:
        parts.append(f"{seconds}s")
    return sign + " ".join(parts)


def convert(json_path, xlsx_path=None):
    json_path = Path(json_path)
    if json_path.is_dir():  # a chat folder was given instead of the file
        json_path = json_path / "messages.json"
    xlsx_path = Path(xlsx_path) if xlsx_path else json_path.with_suffix(".xlsx")
    if not json_path.exists():
        print(f"No messages.json found at {json_path} (empty chat?)")
        return None

    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)
    name = chat_name(json_path)

    # Spaces put thread replies slightly out of order, so sort by send time
    messages = data.get("messages", [])
    timed = [(get_when(m), i, m) for i, m in enumerate(messages)]
    timed.sort(key=lambda t: (t[0] if isinstance(t[0], datetime) else datetime.max, t[1]))

    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title(name)
    ws.append(["Date/Time (Pacific)", "Time Difference", "Person", "Message", "Quoted"])
    for cell in ws[1]:
        cell.font = Font(bold=True)

    prev = None
    chat_time = timedelta(0)
    counts = Counter()
    monthly = {}  # "2025-09" -> Counter of messages per person that month
    for when, _, msg in timed:
        person = (msg.get("creator") or {}).get("name", "") or "(unknown)"
        counts[person] += 1
        local = to_local(when) if isinstance(when, datetime) else when
        if isinstance(when, datetime):
            monthly.setdefault(local.strftime("%Y-%m"), Counter())[person] += 1
        gap = ""
        # Gaps use UTC so a daylight-saving change doesn't add/remove an hour
        if isinstance(when, datetime) and isinstance(prev, datetime):
            delta = when - prev
            gap = format_gap(delta)
            if timedelta(0) <= delta < CHAT_GAP:
                chat_time += delta
        if isinstance(when, datetime):
            prev = when
        ws.append([
            local,
            gap,
            (msg.get("creator") or {}).get("name", ""),
            get_text(msg),
            get_quoted(msg),
        ])

    # Formatting: date column, widths, wrapped text, frozen header
    for row in ws.iter_rows(min_row=2):
        row[0].number_format = "yyyy-mm-dd hh:mm:ss"
        row[3].alignment = Alignment(wrap_text=True, vertical="top")
        row[4].alignment = Alignment(wrap_text=True, vertical="top")
    for col, width in zip("ABCDE", (20, 18, 22, 60, 40)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"

    # Total chat time: sum of every gap shorter than 3 minutes
    message_count = ws.max_row - 1
    total_text = format_gap(chat_time)
    ws.append([])
    ws.append(["Total chat time", total_text])
    ws.append(["(gaps under 3 min)"])
    ws.cell(row=ws.max_row - 1, column=1).font = Font(bold=True)
    ws.cell(row=ws.max_row - 1, column=2).font = Font(bold=True)

    # Message count for each person, most messages first
    ws.append([])
    ws.append(["Person", "Messages"])
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)
    for person, n in counts.most_common():
        ws.append([person, n])

    # Monthly message count on its own sheet: total + one column per person
    people = [p for p, _ in counts.most_common()]
    ms = wb.create_sheet("Monthly")
    ms.append(["Month", "Total"] + people)
    for cell in ms[1]:
        cell.font = Font(bold=True)
    for month in sorted(monthly):
        c = monthly[month]
        ms.append([month, sum(c.values())] + [c.get(p, 0) for p in people])
    ms.column_dimensions["A"].width = 10
    for i in range(len(people)):
        ms.column_dimensions[ms.cell(row=1, column=i + 3).column_letter].width = 16
    ms.freeze_panes = "B2"

    wb.save(xlsx_path)
    if name:
        print(f"Chat: {name}")
    print(f"Saved {message_count} messages to {xlsx_path}")
    print(f"Total chat time (gaps under 3 min): {total_text}")
    for person, n in counts.most_common():
        print(f"  {person}: {n} messages")
    print("Monthly message count:")
    for month in sorted(monthly):
        print(f"  {month}: {sum(monthly[month].values())}")
    return xlsx_path


if __name__ == "__main__":
    # Names in Spaces often have emoji / non-English letters; don't crash printing them
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if len(sys.argv) < 2:
        path = input("Path to messages.json (or the chat folder): ").strip().strip('"')
        convert(path)
    else:
        convert(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
