import os
import json
import subprocess
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse


APP_TITLE = "SCIE + SMS Calendar"

HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", 8000))
DATA_FILE = Path(__file__).with_name("student_events.json")


@dataclass
class Event:
    id: int
    title: str
    date: str
    time: str
    school: str
    category: str
    notes: str
    location: str = ""
    reminders: str = ""
    recurrence: str = ""
    apple_uid: str = ""


def sample_events():
    today = date.today()
    return [
        Event(1, "SCIE science practical", today.isoformat(), "09:00",
              "SCIE", "Class", "Bring lab notebook and calculator."),
        Event(2, "SMS math problem set", (today + timedelta(days=2)).isoformat(),
              "16:00", "SMS", "Assignment", "Finish questions 1-12 before class."),
        Event(3, "Joint university planning", (today + timedelta(days=5)).isoformat(),
              "13:30", "Both", "Activity", "Compare deadlines and required documents."),
    ]


def load_events():
    if not DATA_FILE.exists():
        events = sample_events()
        save_events(events)
        return events
    try:
        with DATA_FILE.open("r", encoding="utf-8") as file:
            return [normalize_event(event) for event in json.load(file)]
    except (OSError, TypeError, json.JSONDecodeError):
        events = sample_events()
        save_events(events)
        return events


def save_events(events):
    with DATA_FILE.open("w", encoding="utf-8") as file:
        json.dump([asdict(event) for event in events], file, indent=2)


def next_event_id(events):
    return max((event.id for event in events), default=0) + 1


def normalize_event(event):
    defaults = {
        "location": "",
        "reminders": "",
        "recurrence": "",
        "apple_uid": "",
    }
    defaults.update(event)
    return Event(**defaults)


def unfold_ics_lines(content):
    lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    unfolded = []
    for line in lines:
        if line.startswith((" ", "\t")) and unfolded:
            unfolded[-1] += line[1:]
        elif line:
            unfolded.append(line)
    return unfolded


def split_ics_name_value(line):
    name, _, value = line.partition(":")
    return name.split(";", 1)[0].upper(), value


def unescape_ics(value):
    return (
        value.replace("\\n", "\n")
        .replace("\\N", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
    )


def escape_ics(value):
    return (
        str(value or "")
        .replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def fold_ics_line(line):
    chunks = []
    while len(line) > 74:
        chunks.append(line[:74])
        line = " " + line[74:]
    chunks.append(line)
    return "\r\n".join(chunks)


def parse_ics_datetime(value):
    clean = value.strip()
    if not clean:
        return "", ""
    if "T" not in clean:
        return clean[:4] + "-" + clean[4:6] + "-" + clean[6:8], ""
    clean = clean.rstrip("Z")
    parsed = datetime.strptime(clean[:15], "%Y%m%dT%H%M%S")
    return parsed.date().isoformat(), parsed.strftime("%H:%M")


def format_ics_datetime(event):
    compact_date = event.date.replace("-", "")
    if event.time:
        return f"{compact_date}T{event.time.replace(':', '')}00"
    return compact_date


def parse_alarm_minutes(trigger):
    value = trigger.strip().upper()
    sign = -1 if value.startswith("-") else 1
    value = value.lstrip("+-")
    if not value.startswith("P"):
        return ""
    days = hours = minutes = 0
    date_part, _, time_part = value[1:].partition("T")
    if date_part.endswith("D"):
        days = int(date_part[:-1] or 0)
    if "H" in time_part:
        hours_text, time_part = time_part.split("H", 1)
        hours = int(hours_text or 0)
    if "M" in time_part:
        minutes = int(time_part.split("M", 1)[0] or 0)
    total = sign * (days * 1440 + hours * 60 + minutes)
    return str(abs(total)) if total else ""


def parse_rrule(rrule):
    result = {}
    for part in rrule.split(";"):
        key, _, value = part.partition("=")
        if key and value:
            result[key.upper()] = value
    return result


def add_months(start_date, months):
    month_index = start_date.month - 1 + months
    year = start_date.year + month_index // 12
    month = month_index % 12 + 1
    last_day = (
        date(year + int(month == 12), 1 if month == 12 else month + 1, 1)
        - timedelta(days=1)
    ).day
    return date(year, month, min(start_date.day, last_day))


def expand_recurrence(start_date, rrule):
    if not rrule:
        return [start_date]
    rule = parse_rrule(rrule)
    frequency = rule.get("FREQ", "").upper()
    interval = max(int(rule.get("INTERVAL", "1")), 1)
    count = min(int(rule.get("COUNT", "52")), 200)
    until = None
    if "UNTIL" in rule:
        until_text = rule["UNTIL"].split("T", 1)[0]
        until = date(int(until_text[:4]), int(
            until_text[4:6]), int(until_text[6:8]))
        count = 200
    occurrences = []
    current = start_date
    for index in range(count):
        if until and current > until:
            break
        occurrences.append(current)
        if frequency == "DAILY":
            current = current + timedelta(days=interval)
        elif frequency == "WEEKLY":
            current = current + timedelta(weeks=interval)
        elif frequency == "MONTHLY":
            current = add_months(start_date, (index + 1) * interval)
        elif frequency == "YEARLY":
            current = add_months(start_date, (index + 1) * interval * 12)
        else:
            break
    return occurrences


def import_ics(content):
    lines = unfold_ics_lines(content)
    raw_events = []
    current = None
    alarm = None
    for line in lines:
        name, value = split_ics_name_value(line)
        if name == "BEGIN" and value == "VEVENT":
            current = {"alarms": []}
        elif name == "END" and value == "VEVENT" and current is not None:
            raw_events.append(current)
            current = None
        elif current is not None and name == "BEGIN" and value == "VALARM":
            alarm = {}
        elif current is not None and name == "END" and value == "VALARM":
            if alarm and alarm.get("TRIGGER"):
                current["alarms"].append(alarm["TRIGGER"])
            alarm = None
        elif alarm is not None:
            alarm[name] = value
        elif current is not None:
            current[name] = value

    events = load_events()
    next_id = next_event_id(events)
    imported = []
    for raw_event in raw_events:
        event_date, event_time = parse_ics_datetime(
            raw_event.get("DTSTART", ""))
        if not event_date:
            continue
        category = unescape_ics(raw_event.get("CATEGORIES", "Imported")).split(",")[
            0] or "Imported"
        reminder_values = [parse_alarm_minutes(
            trigger) for trigger in raw_event.get("alarms", [])]
        reminder_text = ", ".join(
            [value for value in reminder_values if value])
        recurrence = raw_event.get("RRULE", "")
        start_date = date.fromisoformat(event_date)
        for occurrence_index, occurrence_date in enumerate(expand_recurrence(start_date, recurrence)):
            new_event = Event(
                id=next_id,
                title=unescape_ics(raw_event.get("SUMMARY", "Imported Event")),
                date=occurrence_date.isoformat(),
                time=event_time,
                school="Both",
                category=category,
                notes=unescape_ics(raw_event.get("DESCRIPTION", "")),
                location=unescape_ics(raw_event.get("LOCATION", "")),
                reminders=reminder_text,
                recurrence=recurrence if occurrence_index == 0 else "",
                apple_uid=raw_event.get(
                    "UID", "") if occurrence_index == 0 else f"{raw_event.get('UID', '')}-{occurrence_index}",
            )
            imported.append(new_event)
            events.append(new_event)
            next_id += 1
    save_events(events)
    return events, len(imported)


def export_ics(events):
    now = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    recurring_uids = {
        event.apple_uid for event in events if event.apple_uid and event.recurrence}
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//SCIE SMS Calendar//Student Calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:SCIE + SMS Calendar",
    ]
    for event in events:
        if event.apple_uid.rsplit("-", 1)[0] in recurring_uids and not event.recurrence:
            continue
        uid = event.apple_uid or f"student-event-{event.id}@scie-sms-calendar"
        lines.extend([
            "BEGIN:VEVENT",
            f"UID:{escape_ics(uid)}",
            f"DTSTAMP:{now}",
            f"DTSTART:{format_ics_datetime(event)}",
            f"SUMMARY:{escape_ics(event.title)}",
            f"DESCRIPTION:{escape_ics(event.notes)}",
            f"LOCATION:{escape_ics(event.location)}",
            f"CATEGORIES:{escape_ics(event.category)}",
            f"X-SCIE-SMS-SCHOOL:{escape_ics(event.school)}",
        ])
        if event.recurrence:
            lines.append(f"RRULE:{event.recurrence}")
        for reminder in [item.strip() for item in event.reminders.split(",") if item.strip().isdigit()]:
            lines.extend([
                "BEGIN:VALARM",
                f"TRIGGER:-PT{reminder}M",
                "ACTION:DISPLAY",
                f"DESCRIPTION:{escape_ics(event.title)}",
                "END:VALARM",
            ])
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold_ics_line(line) for line in lines) + "\r\n"


APPLE_CALENDAR_SCRIPT = r'''
on cleanText(valueText)
    if valueText is missing value then return ""
    set textValue to valueText as text
    set textValue to my replaceText(textValue, "\\", "\\\\")
    set textValue to my replaceText(textValue, "\"", "\\\"")
    set textValue to my replaceText(textValue, return, "\\n")
    set textValue to my replaceText(textValue, linefeed, "\\n")
    return textValue
end cleanText

on replaceText(sourceText, searchText, replacementText)
    set AppleScript's text item delimiters to searchText
    set textItems to text items of sourceText
    set AppleScript's text item delimiters to replacementText
    set joinedText to textItems as text
    set AppleScript's text item delimiters to ""
    return joinedText
end replaceText

on twoDigits(numberValue)
    if numberValue < 10 then return "0" & numberValue
    return numberValue as text
end twoDigits

on datePart(dateValue)
    set y to year of dateValue as integer
    set m to month of dateValue as integer
    set d to day of dateValue as integer
    return (y as text) & "-" & my twoDigits(m) & "-" & my twoDigits(d)
end datePart

on timePart(dateValue)
    set h to hours of dateValue as integer
    set minValue to minutes of dateValue as integer
    return my twoDigits(h) & ":" & my twoDigits(minValue)
end timePart

set jsonItems to {}
tell application "Calendar"
    set calendarList to calendars
    repeat with calendarItem in calendarList
        set calendarName to name of calendarItem
        set eventList to events of calendarItem
        repeat with eventItem in eventList
            try
                set titleText to summary of eventItem
                set startValue to start date of eventItem
                set locationText to ""
                set notesText to ""
                set uidText to ""
                set recurrenceText to ""
                try
                    set locationText to location of eventItem
                end try
                try
                    set notesText to description of eventItem
                end try
                try
                    set uidText to uid of eventItem
                end try
                try
                    set recurrenceText to recurrence of eventItem
                end try
                set reminderText to ""
                try
                    set alarmList to display alarms of eventItem
                    repeat with alarmItem in alarmList
                        set triggerValue to trigger interval of alarmItem
                        set reminderMinutes to (triggerValue as integer) * -1
                        if reminderMinutes > 0 then
                            if reminderText is "" then
                                set reminderText to reminderMinutes as text
                            else
                                set reminderText to reminderText & ", " & reminderMinutes
                            end if
                        end if
                    end repeat
                end try
                set jsonItem to "{\"title\":\"" & my cleanText(titleText) & "\",\"date\":\"" & my datePart(startValue) & "\",\"time\":\"" & my timePart(startValue) & "\",\"school\":\"Both\",\"category\":\"" & my cleanText(calendarName) & "\",\"notes\":\"" & my cleanText(notesText) & "\",\"location\":\"" & my cleanText(locationText) & "\",\"reminders\":\"" & my cleanText(reminderText) & "\",\"recurrence\":\"" & my cleanText(recurrenceText) & "\",\"apple_uid\":\"" & my cleanText(uidText) & "\"}"
                set end of jsonItems to jsonItem
            end try
        end repeat
    end repeat
end tell
set AppleScript's text item delimiters to ","
set jsonOutput to "[" & (jsonItems as text) & "]"
set AppleScript's text item delimiters to ""
return jsonOutput
'''


def import_apple_calendar():
    result = subprocess.run(
        ["osascript", "-e", APPLE_CALENDAR_SCRIPT],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if result.returncode != 0:
        message = (
            result.stderr or result.stdout or "Apple Calendar permission was denied.").strip()
        raise RuntimeError(message)

    raw_events = json.loads(result.stdout.strip() or "[]")
    events = load_events()
    existing_uids = {event.apple_uid for event in events if event.apple_uid}
    next_id = next_event_id(events)
    imported_count = 0
    for raw_event in raw_events:
        apple_uid = raw_event.get("apple_uid", "")
        if apple_uid and apple_uid in existing_uids:
            continue
        events.append(
            Event(
                id=next_id,
                title=raw_event.get("title") or "Apple Calendar Event",
                date=raw_event.get("date", ""),
                time=raw_event.get("time", ""),
                school=raw_event.get("school", "Both"),
                category=raw_event.get("category", "Apple Calendar"),
                notes=raw_event.get("notes", ""),
                location=raw_event.get("location", ""),
                reminders=raw_event.get("reminders", ""),
                recurrence=raw_event.get("recurrence", ""),
                apple_uid=apple_uid,
            )
        )
        if apple_uid:
            existing_uids.add(apple_uid)
        next_id += 1
        imported_count += 1
    save_events(events)
    return events, imported_count, len(raw_events)


def html_page():
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{APP_TITLE}</title>
  <style>
    :root {{
      color-scheme: light dark;
      --app-bg: #eef0f5;
      --wallpaper-a: rgba(255, 85, 68, .18);
      --wallpaper-b: rgba(0, 122, 255, .18);
      --wallpaper-c: rgba(52, 199, 89, .12);
      --glass: rgba(255, 255, 255, .68);
      --glass-strong: rgba(255, 255, 255, .84);
      --fill: rgba(255, 255, 255, .58);
      --fill-hover: rgba(255, 255, 255, .82);
      --text: #1d1d1f;
      --secondary: #6e6e73;
      --tertiary: #9a9aa0;
      --hairline: rgba(60, 60, 67, .18);
      --shadow: 0 24px 80px rgba(31, 35, 45, .16);
      --accent: #ff3b30;
      --accent-soft: rgba(255, 59, 48, .14);
      --blue: #007aff;
      --green: #34c759;
      --purple: #af52de;
      --orange: #ff9500;
      --danger: #ff453a;
      --radius-lg: 26px;
      --radius-md: 18px;
      --radius-sm: 12px;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "Helvetica Neue", Arial, sans-serif;
    }}

    @media (prefers-color-scheme: dark) {{
      :root {{
        --app-bg: #101013;
        --wallpaper-a: rgba(255, 69, 58, .18);
        --wallpaper-b: rgba(10, 132, 255, .18);
        --wallpaper-c: rgba(48, 209, 88, .10);
        --glass: rgba(31, 31, 35, .62);
        --glass-strong: rgba(42, 42, 46, .82);
        --fill: rgba(58, 58, 62, .52);
        --fill-hover: rgba(72, 72, 78, .76);
        --text: #f5f5f7;
        --secondary: #b9b9c0;
        --tertiary: #7f7f86;
        --hairline: rgba(235, 235, 245, .16);
        --shadow: 0 28px 90px rgba(0, 0, 0, .48);
        --accent: #ff453a;
        --accent-soft: rgba(255, 69, 58, .18);
      }}
    }}

    * {{ box-sizing: border-box; }}

    body {{
      margin: 0;
      min-height: 100vh;
      color: var(--text);
      background:
        radial-gradient(circle at 16% 10%, var(--wallpaper-a), transparent 32%),
        radial-gradient(circle at 86% 4%, var(--wallpaper-b), transparent 30%),
        radial-gradient(circle at 64% 94%, var(--wallpaper-c), transparent 34%),
        var(--app-bg);
      overflow-x: hidden;
    }}

    body, button, input, select, textarea {{
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "Helvetica Neue", Arial, sans-serif;
      letter-spacing: 0;
    }}

    button, input, select, textarea {{ font: inherit; }}
    button {{ -webkit-tap-highlight-color: transparent; }}
    h1, h2, h3, p {{ margin: 0; }}

    .app {{
      width: min(1500px, 100%);
      min-height: 100vh;
      margin: 0 auto;
      padding: 22px;
      display: grid;
      grid-template-columns: minmax(0, 1fr) 360px;
      grid-template-rows: auto minmax(0, 1fr);
      gap: 18px;
    }}

    .glass {{
      background: var(--glass);
      border: 1px solid var(--hairline);
      box-shadow: var(--shadow);
      backdrop-filter: blur(28px) saturate(180%);
      -webkit-backdrop-filter: blur(28px) saturate(180%);
    }}

    .topbar {{
      grid-column: 1 / -1;
      min-height: 74px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      padding: 14px 16px 14px 20px;
      border-radius: var(--radius-lg);
    }}

    .traffic {{
      display: flex;
      gap: 8px;
      align-items: center;
      margin-right: 8px;
    }}

    .dot {{
      width: 12px;
      height: 12px;
      border-radius: 999px;
      box-shadow: inset 0 0 0 1px rgba(0,0,0,.08);
    }}

    .dot.red {{ background: #ff5f57; }}
    .dot.yellow {{ background: #ffbd2e; }}
    .dot.green {{ background: #28c840; }}

    .title-wrap {{
      display: flex;
      align-items: center;
      min-width: 0;
    }}

    h1 {{
      font-size: 24px;
      line-height: 1.1;
      font-weight: 760;
    }}

    .subtitle {{
      color: var(--secondary);
      font-size: 13px;
      margin-top: 3px;
    }}

    .toolbar, .monthbar, .filters, .actions {{
      display: flex;
      align-items: center;
      gap: 9px;
      flex-wrap: wrap;
    }}

    .btn, select, input, textarea {{
      border: 1px solid var(--hairline);
      border-radius: 999px;
      background: var(--fill);
      color: var(--text);
      outline: none;
      transition: transform .18s ease, background .18s ease, border-color .18s ease, box-shadow .18s ease;
    }}

    .btn {{
      min-height: 36px;
      padding: 0 14px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 7px;
      cursor: pointer;
      font-size: 14px;
      font-weight: 650;
    }}

    .icon-btn {{
      width: 36px;
      padding: 0;
      border-radius: 999px;
      font-size: 19px;
    }}

    .btn:hover, select:hover {{
      background: var(--fill-hover);
      transform: translateY(-1px);
    }}

    .btn:active {{
      transform: scale(.96);
    }}

    .primary {{
      background: var(--accent);
      border-color: transparent;
      color: #fff;
      box-shadow: 0 10px 24px rgba(255, 59, 48, .26);
    }}

    .primary:hover {{ background: var(--accent); }}
    .danger {{ background: var(--danger); color: #fff; border-color: transparent; }}

    .panel {{
      border-radius: var(--radius-lg);
      overflow: hidden;
    }}

    .calendar-panel {{
      min-height: 660px;
      display: grid;
      grid-template-rows: auto auto minmax(0, 1fr);
    }}

    .calendar-header {{
      padding: 18px 20px 12px;
      border-bottom: 1px solid var(--hairline);
      background: linear-gradient(to bottom, var(--glass-strong), transparent);
    }}

    .monthbar {{
      justify-content: space-between;
      margin-bottom: 14px;
    }}

    .month-title {{
      font-size: 32px;
      line-height: 1;
      font-weight: 760;
      letter-spacing: 0;
      transition: opacity .18s ease, transform .18s ease;
    }}

    select {{
      appearance: none;
      min-height: 34px;
      padding: 0 34px 0 13px;
      color: var(--secondary);
      font-size: 13px;
      font-weight: 620;
      background-image:
        linear-gradient(45deg, transparent 50%, var(--secondary) 50%),
        linear-gradient(135deg, var(--secondary) 50%, transparent 50%);
      background-position:
        calc(100% - 16px) 14px,
        calc(100% - 11px) 14px;
      background-size: 5px 5px, 5px 5px;
      background-repeat: no-repeat;
    }}

    .calendar {{
      padding: 0 14px 14px;
      display: grid;
      grid-template-columns: repeat(7, minmax(84px, 1fr));
      grid-template-rows: 38px repeat(6, minmax(92px, 1fr));
      gap: 1px;
      background: var(--hairline);
    }}

    .weekday {{
      display: grid;
      place-items: center;
      color: var(--secondary);
      background: var(--glass-strong);
      font-size: 12px;
      font-weight: 700;
      text-transform: uppercase;
    }}

    .day {{
      position: relative;
      min-height: 92px;
      padding: 10px;
      border: 0;
      border-radius: 0;
      background: color-mix(in srgb, var(--glass-strong) 72%, transparent);
      color: var(--text);
      text-align: left;
      overflow: hidden;
      cursor: pointer;
      animation: cellIn .28s ease both;
    }}

    .day:hover {{
      z-index: 1;
      background: var(--fill-hover);
      box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--accent) 38%, transparent);
    }}

    .day.outside {{
      color: var(--tertiary);
      background: color-mix(in srgb, var(--glass) 42%, transparent);
    }}

    .day.today .date-number {{
      background: var(--accent);
      color: white;
    }}

    .day.selected {{
      background: var(--accent-soft);
      box-shadow: inset 0 0 0 2px var(--accent);
    }}

    .date-number {{
      width: 28px;
      height: 28px;
      display: grid;
      place-items: center;
      border-radius: 999px;
      font-size: 14px;
      font-weight: 680;
      margin-bottom: 6px;
      transition: background .18s ease, color .18s ease;
    }}

    .pill {{
      display: flex;
      align-items: center;
      gap: 5px;
      width: 100%;
      margin-top: 4px;
      padding: 4px 7px;
      border-radius: 7px;
      color: #fff;
      overflow: hidden;
      white-space: nowrap;
      text-overflow: ellipsis;
      font-size: 12px;
      font-weight: 650;
      line-height: 1.15;
      box-shadow: 0 4px 12px rgba(0, 0, 0, .10);
    }}

    .pill::before {{
      content: "";
      width: 6px;
      height: 6px;
      border-radius: 999px;
      background: rgba(255,255,255,.9);
      flex: 0 0 auto;
    }}

    .SCIE {{ background: var(--blue); }}
    .SMS {{ background: var(--purple); }}
    .Both {{ background: var(--orange); }}

    .sidebar {{
      min-height: 660px;
      padding: 18px;
      display: grid;
      grid-template-rows: auto auto minmax(0, 1fr) auto;
      gap: 16px;
    }}

    .selected-kicker {{
      color: var(--accent);
      font-size: 13px;
      font-weight: 720;
      margin-bottom: 5px;
    }}

    #selectedTitle {{
      font-size: 26px;
      line-height: 1.12;
      font-weight: 760;
    }}

    .subtle {{
      color: var(--secondary);
      font-size: 14px;
      line-height: 1.45;
    }}

    .stats {{
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 9px;
    }}

    .stat {{
      min-width: 0;
      border: 1px solid var(--hairline);
      border-radius: var(--radius-sm);
      background: var(--fill);
      padding: 11px;
      color: var(--secondary);
      font-size: 12px;
      font-weight: 700;
    }}

    .stat strong {{
      display: block;
      margin-top: 4px;
      color: var(--text);
      font-size: 24px;
      line-height: 1;
    }}

    .agenda {{
      display: flex;
      flex-direction: column;
      gap: 10px;
      overflow: auto;
      padding-right: 2px;
    }}

    .event-card {{
      border: 1px solid var(--hairline);
      border-radius: var(--radius-md);
      background: var(--fill);
      padding: 13px;
      animation: slideUp .24s ease both;
    }}

    .event-card strong {{
      display: block;
      font-size: 15px;
      line-height: 1.25;
      font-weight: 720;
    }}

    .event-meta {{
      color: var(--secondary);
      font-size: 12px;
      font-weight: 620;
      margin-top: 5px;
    }}

    .event-notes {{
      color: var(--secondary);
      margin-top: 9px;
      font-size: 13px;
      line-height: 1.45;
    }}

    .mini-actions {{
      display: flex;
      gap: 8px;
      margin-top: 12px;
    }}

    dialog {{
      width: min(540px, calc(100vw - 28px));
      padding: 0;
      border: 1px solid var(--hairline);
      border-radius: 24px;
      background: var(--glass-strong);
      color: var(--text);
      box-shadow: var(--shadow);
      backdrop-filter: blur(32px) saturate(180%);
      -webkit-backdrop-filter: blur(32px) saturate(180%);
    }}

    dialog::backdrop {{
      background: rgba(0, 0, 0, .32);
      backdrop-filter: blur(10px);
      -webkit-backdrop-filter: blur(10px);
    }}

    form {{
      display: grid;
      gap: 14px;
      padding: 22px;
    }}

    label {{
      display: grid;
      gap: 7px;
      color: var(--secondary);
      font-size: 13px;
      font-weight: 700;
    }}

    input, textarea {{
      width: 100%;
      border-radius: var(--radius-sm);
      padding: 11px 12px;
      background: var(--fill);
      color: var(--text);
    }}

    textarea {{
      min-height: 96px;
      resize: vertical;
    }}

    .form-row {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 12px;
    }}

    @keyframes cellIn {{
      from {{ opacity: 0; transform: scale(.985); }}
      to {{ opacity: 1; transform: scale(1); }}
    }}

    @keyframes slideUp {{
      from {{ opacity: 0; transform: translateY(8px); }}
      to {{ opacity: 1; transform: translateY(0); }}
    }}

    @media (prefers-reduced-motion: reduce) {{
      *, *::before, *::after {{
        animation-duration: .01ms !important;
        transition-duration: .01ms !important;
      }}
    }}

    @media (max-width: 1050px) {{
      .app {{
        grid-template-columns: 1fr;
      }}
      .sidebar, .calendar-panel {{
        min-height: auto;
      }}
    }}

    @media (max-width: 720px) {{
      .app {{
        padding: 12px;
        gap: 12px;
      }}
      .topbar {{
        align-items: flex-start;
        flex-direction: column;
        border-radius: 22px;
      }}
      .calendar {{
        grid-template-columns: repeat(7, minmax(42px, 1fr));
        grid-template-rows: 32px repeat(6, minmax(72px, 1fr));
        padding: 0 8px 8px;
      }}
      .day {{
        min-height: 72px;
        padding: 6px;
      }}
      .pill {{
        font-size: 0;
        width: 8px;
        height: 8px;
        padding: 0;
        display: inline-block;
        margin-right: 3px;
      }}
      .pill::before {{ display: none; }}
      .month-title {{ font-size: 25px; }}
      .form-row {{ grid-template-columns: 1fr; }}
    }}
  </style>
</head>
<body>
  <main class="app">
    <header class="topbar glass">
      <div class="title-wrap">
        <div class="traffic" aria-hidden="true">
          <span class="dot red"></span>
          <span class="dot yellow"></span>
          <span class="dot green"></span>
        </div>
        <div>
          <h1>{APP_TITLE}</h1>
          <p class="subtitle">SCIE and SMS student schedule</p>
        </div>
      </div>
      <div class="toolbar">
        <button class="btn" id="todayBtn" title="Today">Today</button>
        <button class="btn" id="importBtn" title="Import directly from Apple Calendar">Import Calendar</button>
        <button class="btn" id="icsFallbackBtn" title="Import an .ics file instead">Import .ics</button>
        <button class="btn" id="exportBtn" title="Export Apple Calendar .ics">Export Calendar</button>
        <button class="btn primary" id="addBtn" title="Add event">+ Event</button>
        <input id="icsInput" type="file" accept=".ics,text/calendar" hidden>
      </div>
    </header>

    <section class="panel calendar-panel glass">
      <div class="calendar-header">
        <div class="monthbar">
          <div class="toolbar">
            <button class="btn icon-btn" id="previousBtn" title="Previous month" aria-label="Previous month">‹</button>
            <button class="btn icon-btn" id="nextBtn" title="Next month" aria-label="Next month">›</button>
          </div>
          <h2 class="month-title" id="monthTitle"></h2>
          <div class="filters">
            <select id="schoolFilter" aria-label="School filter">
              <option>All</option>
              <option>SCIE</option>
              <option>SMS</option>
              <option>Both</option>
            </select>
            <select id="categoryFilter" aria-label="Category filter">
              <option>All</option>
              <option>Class</option>
              <option>Assignment</option>
              <option>Exam</option>
              <option>Activity</option>
              <option>Reminder</option>
              <option>Imported</option>
            </select>
          </div>
        </div>
      </div>
      <div class="calendar" id="calendar"></div>
    </section>

    <aside class="panel sidebar glass">
      <div>
        <p class="selected-kicker">Selected Day</p>
        <h2 id="selectedTitle"></h2>
        <p class="subtle" id="selectedSummary"></p>
      </div>
      <div class="stats">
        <div class="stat">SCIE<strong id="scieCount">0</strong></div>
        <div class="stat">SMS<strong id="smsCount">0</strong></div>
        <div class="stat">Both<strong id="bothCount">0</strong></div>
      </div>
      <div class="agenda" id="agenda"></div>
      <button class="btn primary" id="addSelectedBtn">+ Add To Day</button>
    </aside>
  </main>

  <dialog id="eventDialog">
    <form method="dialog" id="eventForm">
      <h2 id="dialogTitle">Student Event</h2>
      <input type="hidden" id="eventId">
      <label>Title<input id="titleInput" required maxlength="80"></label>
      <div class="form-row">
        <label>Date<input id="dateInput" type="date" required></label>
        <label>Time<input id="timeInput" type="time"></label>
      </div>
      <label>Location<input id="locationInput" maxlength="120"></label>
      <div class="form-row">
        <label>School
          <select id="schoolInput">
            <option>SCIE</option>
            <option>SMS</option>
            <option>Both</option>
          </select>
        </label>
        <label>Category
          <select id="categoryInput">
            <option>Class</option>
            <option>Assignment</option>
            <option>Exam</option>
            <option>Activity</option>
            <option>Reminder</option>
            <option>Imported</option>
          </select>
        </label>
      </div>
      <div class="form-row">
        <label>Reminders<input id="remindersInput" placeholder="Minutes before, e.g. 10, 30"></label>
        <label>Recurrence<input id="recurrenceInput" placeholder="RRULE, e.g. FREQ=WEEKLY"></label>
      </div>
      <label>Notes<textarea id="notesInput" maxlength="500"></textarea></label>
      <div class="toolbar">
        <button class="btn" value="cancel" type="button" id="cancelBtn">Cancel</button>
        <button class="btn primary" value="default" type="submit">Save</button>
      </div>
    </form>
  </dialog>

  <script>
    const monthTitle = document.querySelector("#monthTitle");
    const calendarEl = document.querySelector("#calendar");
    const agendaEl = document.querySelector("#agenda");
    const selectedTitle = document.querySelector("#selectedTitle");
    const selectedSummary = document.querySelector("#selectedSummary");
    const schoolFilter = document.querySelector("#schoolFilter");
    const categoryFilter = document.querySelector("#categoryFilter");
    const dialog = document.querySelector("#eventDialog");
    const form = document.querySelector("#eventForm");
    const icsInput = document.querySelector("#icsInput");
    const today = new Date();

    let visibleDate = new Date(today.getFullYear(), today.getMonth(), 1);
    let selectedDate = toDateKey(today);
    let events = [];
    const weekdays = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

    function toDateKey(value) {{
      const date = new Date(value);
      return `${{date.getFullYear()}}-${{String(date.getMonth() + 1).padStart(2, "0")}}-${{String(date.getDate()).padStart(2, "0")}}`;
    }}

    function parseLocalDate(key) {{
      const [year, month, day] = key.split("-").map(Number);
      return new Date(year, month - 1, day);
    }}

    function filteredEvents() {{
      return events.filter((event) => {{
        const schoolMatch = schoolFilter.value === "All" || event.school === schoolFilter.value || event.school === "Both";
        const categoryMatch = categoryFilter.value === "All" || event.category === categoryFilter.value;
        return schoolMatch && categoryMatch;
      }});
    }}

    function eventsForDay(key) {{
      return filteredEvents()
        .filter((event) => event.date === key)
        .sort((a, b) => (a.time || "99:99").localeCompare(b.time || "99:99"));
    }}

    function render() {{
      renderCalendar();
      renderSidebar();
    }}

    function renderCalendar() {{
      calendarEl.innerHTML = "";
      weekdays.forEach((day) => {{
        const item = document.createElement("div");
        item.className = "weekday";
        item.textContent = day;
        calendarEl.appendChild(item);
      }});

      monthTitle.textContent = visibleDate.toLocaleDateString(undefined, {{ month: "long", year: "numeric" }});
      const first = new Date(visibleDate.getFullYear(), visibleDate.getMonth(), 1);
      const mondayOffset = (first.getDay() + 6) % 7;
      const gridStart = new Date(first);
      gridStart.setDate(first.getDate() - mondayOffset);

      for (let index = 0; index < 42; index += 1) {{
        const day = new Date(gridStart);
        day.setDate(gridStart.getDate() + index);
        const key = toDateKey(day);
        const dayEvents = eventsForDay(key);
        const button = document.createElement("button");
        button.className = "day";
        button.style.animationDelay = `${{Math.min(index * 8, 160)}}ms`;
        if (day.getMonth() !== visibleDate.getMonth()) button.classList.add("outside");
        if (key === toDateKey(today)) button.classList.add("today");
        if (key === selectedDate) button.classList.add("selected");
        button.innerHTML = `<span class="date-number">${{day.getDate()}}</span>`;
        dayEvents.slice(0, 3).forEach((event) => {{
          const pill = document.createElement("span");
          pill.className = `pill ${{event.school}}`;
          pill.textContent = `${{event.time || "--:--"}} ${{event.title}}`;
          button.appendChild(pill);
        }});
        if (dayEvents.length > 3) {{
          const more = document.createElement("span");
          more.className = "pill Both";
          more.textContent = `+${{dayEvents.length - 3}} more`;
          button.appendChild(more);
        }}
        button.addEventListener("click", () => {{
          selectedDate = key;
          visibleDate = new Date(day.getFullYear(), day.getMonth(), 1);
          render();
        }});
        calendarEl.appendChild(button);
      }}
    }}

    function renderSidebar() {{
      const selected = parseLocalDate(selectedDate);
      const dayEvents = eventsForDay(selectedDate);
      selectedTitle.textContent = selected.toLocaleDateString(undefined, {{ weekday: "long", month: "short", day: "numeric" }});
      selectedSummary.textContent = `${{dayEvents.length}} planned item${{dayEvents.length === 1 ? "" : "s"}}`;

      const monthEvents = filteredEvents().filter((event) => {{
        const eventDate = parseLocalDate(event.date);
        return eventDate.getMonth() === visibleDate.getMonth() && eventDate.getFullYear() === visibleDate.getFullYear();
      }});
      document.querySelector("#scieCount").textContent = monthEvents.filter((event) => event.school === "SCIE").length;
      document.querySelector("#smsCount").textContent = monthEvents.filter((event) => event.school === "SMS").length;
      document.querySelector("#bothCount").textContent = monthEvents.filter((event) => event.school === "Both").length;

      agendaEl.innerHTML = "";
      if (!dayEvents.length) {{
        const empty = document.createElement("p");
        empty.className = "subtle";
        empty.textContent = "No events yet. Add one for this day.";
        agendaEl.appendChild(empty);
        return;
      }}

      dayEvents.forEach((event) => {{
        const card = document.createElement("article");
        card.className = "event-card";
        card.innerHTML = `
          <strong>${{escapeHtml(event.title)}}</strong>
          <div class="event-meta">${{event.time || "--:--"}} · ${{event.school}} · ${{event.category}}${{event.location ? ` · ${{escapeHtml(event.location)}}` : ""}}</div>
          ${{event.reminders ? `<div class="event-meta">Reminder: ${{escapeHtml(event.reminders)}} min before</div>` : ""}}
          ${{event.recurrence ? `<div class="event-meta">Repeats: ${{escapeHtml(event.recurrence)}}</div>` : ""}}
          ${{event.notes ? `<div class="event-notes">${{escapeHtml(event.notes)}}</div>` : ""}}
          <div class="mini-actions">
            <button class="btn" data-edit="${{event.id}}" title="Edit event">Edit</button>
            <button class="btn danger" data-delete="${{event.id}}" title="Delete event">Delete</button>
          </div>
        `;
        agendaEl.appendChild(card);
      }});
    }}

    function escapeHtml(value) {{
      return String(value)
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#039;");
    }}

    function openDialog(event = null) {{
      document.querySelector("#dialogTitle").textContent = event ? "Edit Event" : "New Event";
      document.querySelector("#eventId").value = event ? event.id : "";
      document.querySelector("#titleInput").value = event ? event.title : "";
      document.querySelector("#dateInput").value = event ? event.date : selectedDate;
      document.querySelector("#timeInput").value = event ? event.time : "09:00";
      document.querySelector("#locationInput").value = event ? event.location || "" : "";
      document.querySelector("#schoolInput").value = event ? event.school : "SCIE";
      document.querySelector("#categoryInput").value = event ? event.category : "Class";
      document.querySelector("#remindersInput").value = event ? event.reminders || "" : "";
      document.querySelector("#recurrenceInput").value = event ? event.recurrence || "" : "";
      document.querySelector("#notesInput").value = event ? event.notes : "";
      dialog.showModal();
    }}

    async function saveEvent(event) {{
      const response = await fetch("/api/events", {{
        method: event.id ? "PUT" : "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify(event),
      }});
      events = await response.json();
      selectedDate = event.date;
      const eventDate = parseLocalDate(event.date);
      visibleDate = new Date(eventDate.getFullYear(), eventDate.getMonth(), 1);
      render();
    }}

    async function deleteEvent(id) {{
      const response = await fetch(`/api/events/${{id}}`, {{ method: "DELETE" }});
      events = await response.json();
      render();
    }}

    async function importCalendar(file) {{
      const content = await file.text();
      const response = await fetch("/api/import", {{
        method: "POST",
        headers: {{ "Content-Type": "text/calendar" }},
        body: content,
      }});
      const result = await response.json();
      events = result.events;
      render();
      alert(`Imported ${{result.imported}} event${{result.imported === 1 ? "" : "s"}}.`);
    }}

    async function importAppleCalendar() {{
      const importButton = document.querySelector("#importBtn");
      importButton.disabled = true;
      importButton.textContent = "Importing...";
      try {{
        const response = await fetch("/api/apple-calendar/import", {{ method: "POST" }});
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "Apple Calendar import failed.");
        events = result.events;
        render();
        alert(`Imported ${{result.imported}} new event${{result.imported === 1 ? "" : "s"}} from ${{result.scanned}} Apple Calendar event${{result.scanned === 1 ? "" : "s"}}.`);
      }} catch (error) {{
        alert(`${{error.message}}\\n\\nYou can still use Import .ics as a fallback.`);
      }} finally {{
        importButton.disabled = false;
        importButton.textContent = "Import Calendar";
      }}
    }}

    function exportCalendar() {{
      window.location.href = "/api/export";
    }}

    document.querySelector("#previousBtn").addEventListener("click", () => {{
      visibleDate = new Date(visibleDate.getFullYear(), visibleDate.getMonth() - 1, 1);
      render();
    }});
    document.querySelector("#nextBtn").addEventListener("click", () => {{
      visibleDate = new Date(visibleDate.getFullYear(), visibleDate.getMonth() + 1, 1);
      render();
    }});
    document.querySelector("#todayBtn").addEventListener("click", () => {{
      selectedDate = toDateKey(today);
      visibleDate = new Date(today.getFullYear(), today.getMonth(), 1);
      render();
    }});

    document.querySelector("#importBtn").addEventListener("click", importAppleCalendar);
    document.querySelector("#icsFallbackBtn").addEventListener("click", () => icsInput.click());
    document.querySelector("#exportBtn").addEventListener("click", exportCalendar);
    icsInput.addEventListener("change", () => {{
      const file = icsInput.files[0];
      if (file) importCalendar(file);
      icsInput.value = "";
    }});
    document.querySelector("#addBtn").addEventListener("click", () => openDialog());
    document.querySelector("#addSelectedBtn").addEventListener("click", () => openDialog());
    document.querySelector("#cancelBtn").addEventListener("click", () => dialog.close());
    schoolFilter.addEventListener("change", render);
    categoryFilter.addEventListener("change", render);

    agendaEl.addEventListener("click", (clickEvent) => {{
      const editId = clickEvent.target.dataset.edit;
      const deleteId = clickEvent.target.dataset.delete;
      if (editId) openDialog(events.find((event) => String(event.id) === editId));
      if (deleteId && confirm("Delete this event?")) deleteEvent(deleteId);
    }});

    form.addEventListener("submit", (submitEvent) => {{
      submitEvent.preventDefault();
      const event = {{
        id: Number(document.querySelector("#eventId").value) || null,
        title: document.querySelector("#titleInput").value.trim(),
        date: document.querySelector("#dateInput").value,
        time: document.querySelector("#timeInput").value,
        location: document.querySelector("#locationInput").value.trim(),
        school: document.querySelector("#schoolInput").value,
        category: document.querySelector("#categoryInput").value,
        reminders: document.querySelector("#remindersInput").value.trim(),
        recurrence: document.querySelector("#recurrenceInput").value.trim(),
        notes: document.querySelector("#notesInput").value.trim(),
      }};
      if (!event.title || !event.date) return;
      dialog.close();
      saveEvent(event);
    }});

    fetch("/api/events")
      .then((response) => response.json())
      .then((data) => {{
        events = data;
        render();
      }});
  </script>
</body>
</html>"""


class CalendarRequestHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self.send_html(html_page())
            return
        if parsed.path == "/api/events":
            self.send_json([asdict(event) for event in load_events()])
            return
        if parsed.path == "/api/export":
            self.send_ics(export_ics(load_events()))
            return
        self.send_error(404)

    def do_PUT(self):
        if self.path != "/api/events":
            self.send_error(404)
            return
        payload = self.read_json()
        events = load_events()
        event_id = int(payload.get("id", 0))
        for index, event in enumerate(events):
            if event.id == event_id:
                events[index] = Event(
                    id=event_id,
                    title=payload.get("title", "").strip(),
                    date=payload.get("date", ""),
                    time=payload.get("time", ""),
                    school=payload.get("school", "SCIE"),
                    category=payload.get("category", "Class"),
                    notes=payload.get("notes", "").strip(),
                    location=payload.get("location", "").strip(),
                    reminders=payload.get("reminders", "").strip(),
                    recurrence=payload.get("recurrence", "").strip(),
                    apple_uid=payload.get(
                        "apple_uid", event.apple_uid).strip(),
                )
                break
        save_events(events)
        self.send_json([asdict(event) for event in events])

    def do_POST(self):
        if self.path == "/api/apple-calendar/import":
            try:
                events, imported_count, scanned_count = import_apple_calendar()
            except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
                self.send_json(
                    {
                        "error": (
                            "Could not access Apple Calendar. Allow Calendar/Automation "
                            f"permission for your terminal or browser helper, then try again. Details: {error}"
                        )
                    },
                    status=500,
                )
                return
            self.send_json({
                "imported": imported_count,
                "scanned": scanned_count,
                "events": [asdict(event) for event in events],
            })
            return
        if self.path == "/api/import":
            length = int(self.headers.get("Content-Length", "0"))
            content = self.rfile.read(length).decode("utf-8")
            events, imported_count = import_ics(content)
            self.send_json({
                "imported": imported_count,
                "events": [asdict(event) for event in events],
            })
            return
        if self.path != "/api/events":
            self.send_error(404)
            return
        payload = self.read_json()
        events = load_events()
        events.append(
            Event(
                id=next_event_id(events),
                title=payload.get("title", "").strip(),
                date=payload.get("date", ""),
                time=payload.get("time", ""),
                school=payload.get("school", "SCIE"),
                category=payload.get("category", "Class"),
                notes=payload.get("notes", "").strip(),
                location=payload.get("location", "").strip(),
                reminders=payload.get("reminders", "").strip(),
                recurrence=payload.get("recurrence", "").strip(),
                apple_uid=payload.get("apple_uid", "").strip(),
            )
        )
        save_events(events)
        self.send_json([asdict(event) for event in events])

    def do_DELETE(self):
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/api/events/"):
            self.send_error(404)
            return
        event_id = int(parsed.path.rsplit("/", 1)[-1])
        events = [event for event in load_events() if event.id != event_id]
        save_events(events)
        self.send_json([asdict(event) for event in events])

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length).decode("utf-8")
        return json.loads(raw_body or "{}")

    def send_html(self, content):
        body = content.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, content, status=200):
        body = json.dumps(content).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_ics(self, content):
        body = content.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/calendar; charset=utf-8")
        self.send_header("Content-Disposition",
                         'attachment; filename="scie-sms-calendar.ics"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


def create_server():
    for port in range(PORT, PORT + 20):
        try:
            return ThreadingHTTPServer((HOST, port), CalendarRequestHandler)
        except OSError:
            continue
    raise OSError(f"No available local port from {PORT} to {PORT + 19}.")


def main():
    server = create_server()
    host, port = server.server_address
    print(f"{APP_TITLE} is running at http://{host}:{port}")
    print("Press Ctrl+C to stop the server.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nCalendar server stopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
