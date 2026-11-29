"""iCloud Calendar over CalDAV.

Events are identified by their CalDAV URL (`event_id`). iCloud answers any UID
filter in a calendar-query with 412, so lookups by UID are not used.
"""

from __future__ import annotations

import os
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import caldav
import icalendar

from .config import load_credentials

CALDAV_URL = "https://caldav.icloud.com/"
_DESCRIPTION_LIMIT = 2000

_lock = threading.Lock()
_principal: caldav.Principal | None = None


class CalendarError(RuntimeError):
    pass


# --------------------------------------------------------------------------- time helpers


def local_zone() -> ZoneInfo:
    name = os.environ.get("ICLOUD_TIMEZONE")
    if not name:
        try:
            target = Path("/etc/localtime").resolve()
            name = str(target).split("zoneinfo/", 1)[1]
        except (OSError, IndexError):
            name = "UTC"
    return ZoneInfo(name)


def parse_when(value: str, *, all_day: bool = False) -> date | datetime:
    """Parse an ISO 8601 date or datetime. Naive datetimes are taken as local time."""
    value = value.strip()
    try:
        if all_day or len(value) == 10:
            parsed: date | datetime = date.fromisoformat(value[:10])
            if all_day:
                return parsed
            return datetime.combine(parsed, datetime.min.time(), tzinfo=local_zone())
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CalendarError(f"Could not parse '{value}' as an ISO 8601 date/datetime (e.g. 2026-12-01T09:30).") from exc
    return dt if dt.tzinfo else dt.replace(tzinfo=local_zone())


def _fmt(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.isoformat()
        return value.astimezone(local_zone()).isoformat()
    return value.isoformat()


# --------------------------------------------------------------------------- connection


def _get_principal() -> caldav.Principal:
    global _principal
    with _lock:
        if _principal is None:
            creds = load_credentials()
            client = caldav.DAVClient(
                url=CALDAV_URL,
                username=creds.username,
                password=creds.password,
                features="icloud",
                timeout=30,
            )
            try:
                _principal = client.principal()
            except caldav.lib.error.AuthorizationError as exc:
                raise CalendarError(
                    "iCloud rejected the credentials. Check the Apple ID and that the password is an "
                    "app-specific password (re-run `icloud-mcp setup`)."
                ) from exc
        return _principal


def _event_calendars() -> list[caldav.Calendar]:
    cals = []
    for cal in _get_principal().get_calendars():
        try:
            comps = cal.get_supported_components()
        except Exception:
            comps = ["VEVENT"]
        if "VEVENT" in comps:
            cals.append(cal)
    return cals


def _find_calendar(name_or_id: str) -> caldav.Calendar:
    cals = _event_calendars()
    for cal in cals:
        if str(cal.url) == name_or_id:
            return cal
    matches = [c for c in cals if (c.get_display_name() or "").casefold() == name_or_id.casefold()]
    if len(matches) == 1:
        return matches[0]
    names = ", ".join(sorted(c.get_display_name() or str(c.url) for c in cals))
    if not matches:
        raise CalendarError(f"No calendar named '{name_or_id}'. Available: {names}")
    raise CalendarError(f"Several calendars are named '{name_or_id}'; pass its calendar_id instead.")


def _calendar_for_url(url: str) -> caldav.Calendar:
    for cal in _event_calendars():
        base = str(cal.url)
        if url.startswith(base):
            return cal
    raise CalendarError(f"event_id '{url}' does not belong to any of your calendars. Use an event_id from list_events.")


# --------------------------------------------------------------------------- serialisation


def _serialise(event: caldav.Event, cal_name: str) -> dict[str, Any]:
    comp = event.icalendar_component
    start = comp.get("dtstart").dt if comp.get("dtstart") else None
    end = comp.get("dtend").dt if comp.get("dtend") else None
    if end is None and start is not None and comp.get("duration"):
        end = start + comp.get("duration").dt
    all_day = isinstance(start, date) and not isinstance(start, datetime)
    if all_day and isinstance(end, date):
        end = end - timedelta(days=1)  # report the last day inclusively
    description = str(comp.get("description") or "")
    if len(description) > _DESCRIPTION_LIMIT:
        description = description[:_DESCRIPTION_LIMIT] + "…"
    attendees = comp.get("attendee") or []
    if not isinstance(attendees, list):
        attendees = [attendees]
    return {
        "event_id": str(event.url),
        "calendar": cal_name,
        "summary": str(comp.get("summary") or ""),
        "start": _fmt(start),
        "end": _fmt(end),
        "all_day": all_day,
        "location": str(comp.get("location") or "") or None,
        "description": description or None,
        "status": str(comp.get("status") or "") or None,
        "recurring": bool(comp.get("rrule") or comp.get("recurrence-id")),
        "attendees": [str(a).removeprefix("mailto:").removeprefix("MAILTO:") for a in attendees],
        "uid": str(comp.get("uid") or ""),
    }


# --------------------------------------------------------------------------- operations


def list_calendars() -> list[dict[str, Any]]:
    return [
        {"name": cal.get_display_name(), "calendar_id": str(cal.url)}
        for cal in _event_calendars()
    ]


def list_events(
    start: str,
    end: str,
    calendar: str | None = None,
    query: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    start_dt = parse_when(start)
    end_dt = parse_when(end)
    if end_dt <= start_dt:
        raise CalendarError("end must be after start.")
    if end_dt - start_dt > timedelta(days=366):
        raise CalendarError("Range is limited to one year; narrow start/end.")
    cals = [_find_calendar(calendar)] if calendar else _event_calendars()
    needle = query.casefold() if query else None
    events: list[dict[str, Any]] = []
    for cal in cals:
        name = cal.get_display_name()
        for ev in cal.search(event=True, start=start_dt, end=end_dt, expand=True):
            item = _serialise(ev, name)
            if needle:
                haystack = " ".join(str(item.get(k) or "") for k in ("summary", "location", "description")).casefold()
                if needle not in haystack:
                    continue
            events.append(item)

    def sort_key(item: dict[str, Any]) -> str:
        return item["start"] or ""

    events.sort(key=sort_key)
    return {"count": len(events), "truncated": len(events) > limit, "events": events[:limit]}


def _build_times(start: str, end: str | None, all_day: bool) -> tuple[date | datetime, date | datetime]:
    dtstart = parse_when(start, all_day=all_day)
    if all_day:
        last = parse_when(end, all_day=True) if end else dtstart
        dtend = last + timedelta(days=1)  # DTEND is exclusive in iCalendar
    else:
        dtend = parse_when(end) if end else dtstart + timedelta(hours=1)
    if dtend <= dtstart:
        raise CalendarError("end must be after start.")
    return dtstart, dtend


def create_event(
    calendar: str,
    summary: str,
    start: str,
    end: str | None = None,
    all_day: bool = False,
    location: str | None = None,
    description: str | None = None,
    alert_minutes_before: int | None = None,
) -> dict[str, Any]:
    cal = _find_calendar(calendar)
    dtstart, dtend = _build_times(start, end, all_day)
    vevent = icalendar.Event()
    vevent.add("uid", f"{uuid.uuid4()}@icloud-mcp")
    vevent.add("dtstamp", datetime.now(timezone.utc))
    vevent.add("summary", summary)
    vevent.add("dtstart", dtstart)
    vevent.add("dtend", dtend)
    if location:
        vevent.add("location", location)
    if description:
        vevent.add("description", description)
    if alert_minutes_before is not None:
        alarm = icalendar.Alarm()
        alarm.add("action", "DISPLAY")
        alarm.add("description", summary)
        alarm.add("trigger", timedelta(minutes=-alert_minutes_before))
        vevent.add_component(alarm)
    vcal = icalendar.Calendar()
    vcal.add("prodid", "-//icloud-mcp//EN")
    vcal.add("version", "2.0")
    vcal.add_component(vevent)
    saved = cal.add_event(vcal.to_ical().decode())
    return _serialise(saved, cal.get_display_name())


def update_event(
    event_id: str,
    summary: str | None = None,
    start: str | None = None,
    end: str | None = None,
    all_day: bool | None = None,
    location: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    cal = _calendar_for_url(event_id)
    ev = cal.event_by_url(event_id)
    ev.load()
    comp = ev.icalendar_component

    def replace(prop: str, value: Any) -> None:
        comp.pop(prop, None)
        if value not in (None, ""):
            comp.add(prop, value)

    if summary is not None:
        replace("summary", summary)
    if location is not None:
        replace("location", location)
    if description is not None:
        replace("description", description)

    if start is not None or end is not None or all_day is not None:
        old_start = comp.get("dtstart").dt
        old_end = comp.get("dtend").dt if comp.get("dtend") else old_start + comp.get("duration").dt
        was_all_day = not isinstance(old_start, datetime)
        is_all_day = was_all_day if all_day is None else all_day
        if start is None:
            if is_all_day != was_all_day:
                raise CalendarError("Pass start (and end) when switching between all-day and timed.")
            new_start = old_start
            if end is not None:
                new_end = _build_times(_fmt(old_start), end, is_all_day)[1]
            else:
                new_end = old_end
        elif end is None and is_all_day == was_all_day:
            new_start = parse_when(start, all_day=is_all_day)
            new_end = new_start + (old_end - old_start)  # keep the duration
        else:
            new_start, new_end = _build_times(start, end, is_all_day)
        comp.pop("duration", None)
        replace("dtstart", new_start)
        replace("dtend", new_end)

    replace("dtstamp", datetime.now(timezone.utc))
    seq = int(comp.get("sequence", 0)) + 1
    replace("sequence", seq)
    ev.save()
    return _serialise(ev, cal.get_display_name())


def delete_event(event_id: str) -> dict[str, Any]:
    cal = _calendar_for_url(event_id)
    ev = cal.event_by_url(event_id)
    ev.load()
    info = _serialise(ev, cal.get_display_name())
    ev.delete()
    return {"deleted": True, "event": info}
