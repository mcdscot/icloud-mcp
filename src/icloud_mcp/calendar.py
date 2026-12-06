"""iCloud Calendar over CalDAV, plus the read-only calendars you subscribe to.

Own events are identified by their CalDAV URL (`event_id`). iCloud answers any UID
filter in a calendar-query with 412, so lookups by UID are not used.

Subscribed calendars (webcal feeds) are stored in iCloud only as a link: the
collection holds no events and devices download the feed themselves. This module
does the same, caching each feed briefly. Feed URLs often embed private access
tokens, so they are never returned to callers; only the publisher's host is.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import caldav
import icalendar
import recurring_ical_events
import truststore
from lxml import etree

from .config import load_credentials

CALDAV_URL = "https://caldav.icloud.com/"
_DESCRIPTION_LIMIT = 2000
FEED_TTL_SECONDS = 900
_FEED_MAX_BYTES = 10 * 1024 * 1024
SUBSCRIBED_PREFIX = "subscribed:"

_NS = {
    "d": "DAV:",
    "c": "urn:ietf:params:xml:ns:caldav",
    "cs": "http://calendarserver.org/ns/",
}
_PROPFIND = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:cs="http://calendarserver.org/ns/">'
    "<d:prop><d:displayname/><d:resourcetype/><c:supported-calendar-component-set/><cs:source/></d:prop>"
    "</d:propfind>"
)

_lock = threading.Lock()
_principal: caldav.Principal | None = None
_feed_lock = threading.Lock()
_feed_cache: dict[str, tuple[float, icalendar.Calendar]] = {}


class CalendarError(RuntimeError):
    pass


@dataclass(frozen=True)
class CalendarInfo:
    url: str
    name: str
    kind: str  # "calendar" (own or shared with you) or "subscribed" (read-only feed)
    components: tuple[str, ...]
    source: str | None = None  # feed URL for subscribed calendars; never returned to callers

    @property
    def read_only(self) -> bool:
        return self.kind == "subscribed"

    @property
    def publisher(self) -> str | None:
        return urlsplit(self.source).hostname if self.source else None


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


# --------------------------------------------------------------------------- connection and discovery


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


_SAFE_XML_PARSER = etree.XMLParser(resolve_entities=False, no_network=True)


def parse_collections(xml: bytes, base_url: str) -> list[CalendarInfo]:
    """Turn a depth-1 PROPFIND of the calendar home into calendars and subscriptions.

    Keeps event calendars and subscribed feeds; drops task-only collections (the
    legacy CalDAV Reminders lists iCloud marks with ⚠️), inbox/outbox and the like.
    """
    out: list[CalendarInfo] = []
    for resp in etree.fromstring(xml, parser=_SAFE_XML_PARSER).findall("d:response", _NS):
        href = resp.findtext("d:href", namespaces=_NS) or ""
        props = [
            ps.find("d:prop", _NS)
            for ps in resp.findall("d:propstat", _NS)
            if "200" in (ps.findtext("d:status", namespaces=_NS) or "")
        ]

        def find(path: str) -> Any:
            for prop in props:
                if prop is not None and (el := prop.find(path, _NS)) is not None:
                    return el
            return None

        rtype = find("d:resourcetype")
        types = {etree.QName(child).localname for child in rtype} if rtype is not None else set()
        comps_el = find("c:supported-calendar-component-set")
        comps = tuple(c.get("name", "") for c in comps_el) if comps_el is not None else ()
        name_el = find("d:displayname")
        name = (name_el.text or "").strip() if name_el is not None else ""
        url = urljoin(base_url, href)
        if "subscribed" in types:
            src_el = find("cs:source")
            source = src_el.findtext("d:href", namespaces=_NS) if src_el is not None else None
            if source:
                out.append(CalendarInfo(url, name or "Subscribed calendar", "subscribed", comps or ("VEVENT",), source))
        elif "calendar" in types and (not comps or "VEVENT" in comps):
            out.append(CalendarInfo(url, name or href.rstrip("/").rsplit("/", 1)[-1], "calendar", comps))
    return out


def _collections() -> list[CalendarInfo]:
    home = _get_principal().calendar_home_set
    response = home.client.propfind(str(home.url), _PROPFIND, depth=1)
    raw = response.raw if isinstance(response.raw, bytes) else response.raw.encode()
    return parse_collections(raw, str(home.url))


def _own(infos: list[CalendarInfo]) -> list[CalendarInfo]:
    return [i for i in infos if not i.read_only]


def _caldav_calendar(info: CalendarInfo) -> caldav.Calendar:
    return caldav.Calendar(client=_get_principal().client, url=info.url, name=info.name)


def _match(infos: list[CalendarInfo], name_or_id: str) -> CalendarInfo:
    for info in infos:
        if info.url == name_or_id:
            return info
    matches = [i for i in infos if i.name.casefold() == name_or_id.casefold()]
    if len(matches) == 1:
        return matches[0]
    names = ", ".join(sorted(i.name for i in infos))
    if not matches:
        raise CalendarError(f"No calendar named '{name_or_id}'. Available: {names}")
    raise CalendarError(f"Several calendars are named '{name_or_id}'; pass its calendar_id instead.")


def _find_writable(name_or_id: str) -> CalendarInfo:
    infos = _collections()
    info = _match(infos, name_or_id)
    if info.read_only:
        raise CalendarError(
            f"'{info.name}' is a subscribed calendar and is read-only; change it at its source ({info.publisher})."
        )
    return info


def _info_for_event(event_id: str) -> CalendarInfo:
    if event_id.startswith(SUBSCRIBED_PREFIX):
        raise CalendarError("That event is from a subscribed calendar and is read-only; change it at its source.")
    for info in _own(_collections()):
        if event_id.startswith(info.url):
            return info
    raise CalendarError(f"event_id '{event_id}' does not belong to any of your calendars. Use an event_id from list_events.")


# --------------------------------------------------------------------------- subscribed feeds


def _ssl_context(legacy: bool) -> ssl.SSLContext:
    ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # system trust store; certificates still verified
    if legacy:
        # Some feed hosts still use small Diffie-Hellman keys, which OpenSSL rejects at its default level.
        ctx.set_ciphers("DEFAULT@SECLEVEL=1")
    return ctx


def _validate_feed_url(url: str) -> str:
    """Ensure a subscribed calendar URL uses http(s) and resolves only to public IPs."""
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise CalendarError(f"unsupported feed URL scheme: {parsed.scheme or 'none'}")
    host = parsed.hostname
    if not host:
        raise CalendarError("feed URL has no hostname")
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme.lower() == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise CalendarError(f"could not resolve feed host ({type(exc).__name__})") from exc
    for _, _, _, _, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise CalendarError("feed URL resolves to a disallowed non-public address")
    return url


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> urllib.request.Request | None:
        _validate_feed_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url: str) -> bytes:
    _validate_feed_url(url)
    request = urllib.request.Request(url, headers={"User-Agent": "icloud-mcp (+https://github.com/mcdscot/icloud-mcp)"})
    last_error: Exception | None = None
    for legacy in (False, True):
        opener = urllib.request.build_opener(
            _SafeRedirectHandler(),
            urllib.request.HTTPSHandler(context=_ssl_context(legacy)),
        )
        try:
            with opener.open(request, timeout=20) as resp:
                data = resp.read(_FEED_MAX_BYTES + 1)
            if len(data) > _FEED_MAX_BYTES:
                raise CalendarError("feed is larger than 10 MB")
            return data
        except (ssl.SSLError, urllib.error.URLError) as exc:
            reason = getattr(exc, "reason", exc)
            last_error = exc
            if legacy or "DH_KEY_TOO_SMALL" not in str(reason):
                break
    raise CalendarError(f"could not download the feed ({type(last_error).__name__})")


def fetch_feed(source: str) -> icalendar.Calendar:
    url = "https://" + source.split("://", 1)[1] if source.lower().startswith("webcal://") else source
    now = time.monotonic()
    with _feed_lock:
        cached = _feed_cache.get(url)
        if cached and now - cached[0] < FEED_TTL_SECONDS:
            return cached[1]
    try:
        cal = icalendar.Calendar.from_ical(_download(url))
    except ValueError as exc:
        raise CalendarError("the feed is not valid iCalendar data") from exc
    with _feed_lock:
        _feed_cache[url] = (now, cal)
    return cal


def feed_events(cal: icalendar.Calendar, start: datetime, end: datetime) -> list[icalendar.Event]:
    return [c for c in recurring_ical_events.of(cal).between(start, end) if c.name == "VEVENT"]


# --------------------------------------------------------------------------- serialisation


def serialise_component(comp: icalendar.cal.Component, calendar: str, event_id: str, read_only: bool) -> dict[str, Any]:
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
        "event_id": event_id,
        "calendar": calendar,
        "read_only": read_only,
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


def _serialise(event: caldav.Event, cal_name: str) -> dict[str, Any]:
    return serialise_component(event.icalendar_component, cal_name, str(event.url), read_only=False)


# --------------------------------------------------------------------------- operations


def list_calendars() -> list[dict[str, Any]]:
    out = []
    for info in _collections():
        item: dict[str, Any] = {
            "name": info.name,
            "calendar_id": info.url,
            "kind": info.kind,
            "read_only": info.read_only,
        }
        if info.read_only:
            item["publisher"] = info.publisher
        out.append(item)
    return out


def list_events(
    start: str,
    end: str,
    calendar: str | None = None,
    query: str | None = None,
    limit: int = 100,
    include_subscribed: bool = True,
) -> dict[str, Any]:
    start_dt = parse_when(start)
    end_dt = parse_when(end)
    if end_dt <= start_dt:
        raise CalendarError("end must be after start.")
    if end_dt - start_dt > timedelta(days=366):
        raise CalendarError("Range is limited to one year; narrow start/end.")
    infos = _collections()
    if calendar:
        infos = [_match(infos, calendar)]
    elif not include_subscribed:
        infos = _own(infos)
    needle = query.casefold() if query else None
    events: list[dict[str, Any]] = []
    warnings: list[dict[str, str]] = []
    for info in infos:
        if info.read_only:
            try:
                comps = feed_events(fetch_feed(info.source or ""), start_dt, end_dt)
            except CalendarError as exc:
                warnings.append({"calendar": info.name, "error": str(exc)})
                continue
            items = []
            for comp in comps:
                rid = comp.get("recurrence-id")
                key = f"{comp.get('uid', '')}@{_fmt(rid.dt) if rid else _fmt(comp.get('dtstart').dt)}"
                items.append(serialise_component(comp, info.name, f"{SUBSCRIBED_PREFIX}{key}", read_only=True))
        else:
            items = [
                _serialise(ev, info.name)
                for ev in _caldav_calendar(info).search(event=True, start=start_dt, end=end_dt, expand=True)
            ]
        for item in items:
            if needle:
                haystack = " ".join(str(item.get(k) or "") for k in ("summary", "location", "description")).casefold()
                if needle not in haystack:
                    continue
            events.append(item)

    events.sort(key=lambda item: item["start"] or "")
    result: dict[str, Any] = {"count": len(events), "truncated": len(events) > limit, "events": events[:limit]}
    if warnings:
        result["warnings"] = warnings
    return result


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
    info = _find_writable(calendar)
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
    saved = _caldav_calendar(info).add_event(vcal.to_ical().decode())
    return _serialise(saved, info.name)


def update_event(
    event_id: str,
    summary: str | None = None,
    start: str | None = None,
    end: str | None = None,
    all_day: bool | None = None,
    location: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    info = _info_for_event(event_id)
    ev = _caldav_calendar(info).event_by_url(event_id)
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
    return _serialise(ev, info.name)


def delete_event(event_id: str) -> dict[str, Any]:
    info = _info_for_event(event_id)
    ev = _caldav_calendar(info).event_by_url(event_id)
    ev.load()
    result = _serialise(ev, info.name)
    ev.delete()
    return {"deleted": True, "event": result}
