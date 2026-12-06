from datetime import datetime, timezone

import icalendar
import pytest

from icloud_mcp import calendar as cal

BASE = "https://p01-caldav.icloud.com:443/123/calendars/"

PROPFIND = b"""<?xml version="1.0" encoding="UTF-8"?>
<multistatus xmlns="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav" xmlns:CS="http://calendarserver.org/ns/">
  <response><href>/123/calendars/home/</href><propstat><prop>
    <displayname>Home</displayname><resourcetype><collection/><C:calendar/></resourcetype>
    <C:supported-calendar-component-set><C:comp name="VEVENT"/></C:supported-calendar-component-set>
  </prop><status>HTTP/1.1 200 OK</status></propstat></response>
  <response><href>/123/calendars/tasks/</href><propstat><prop>
    <displayname>Reminders \xe2\x9a\xa0\xef\xb8\x8f</displayname><resourcetype><collection/><C:calendar/></resourcetype>
    <C:supported-calendar-component-set><C:comp name="VTODO"/></C:supported-calendar-component-set>
  </prop><status>HTTP/1.1 200 OK</status></propstat></response>
  <response><href>/123/calendars/SUB-1/</href><propstat><prop>
    <displayname>Rugby Fixtures</displayname><resourcetype><collection/><CS:subscribed/></resourcetype>
    <CS:source><href>webcal://feeds.example.com/private/abc123secret.ics</href></CS:source>
  </prop><status>HTTP/1.1 200 OK</status></propstat></response>
  <response><href>/123/calendars/inbox/</href><propstat><prop>
    <resourcetype><collection/><C:schedule-inbox/></resourcetype>
  </prop><status>HTTP/1.1 200 OK</status></propstat></response>
</multistatus>"""

FEED = b"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:weekly-run@example.com
DTSTART:20261201T070000Z
DTEND:20261201T080000Z
RRULE:FREQ=WEEKLY;COUNT=4
SUMMARY:Easy run
END:VEVENT
BEGIN:VEVENT
UID:match@example.com
DTSTART;VALUE=DATE:20261212
DTEND;VALUE=DATE:20261213
SUMMARY:Scotland v Somebody
END:VEVENT
END:VCALENDAR
"""


def test_parse_collections_keeps_events_and_subscriptions_only():
    infos = cal.parse_collections(PROPFIND, BASE)
    assert [(i.name, i.kind) for i in infos] == [("Home", "calendar"), ("Rugby Fixtures", "subscribed")]
    assert infos[0].url == BASE + "home/"
    assert infos[1].read_only and infos[1].publisher == "feeds.example.com"


def test_list_calendars_never_exposes_feed_url(monkeypatch):
    monkeypatch.setattr(cal, "_collections", lambda: cal.parse_collections(PROPFIND, BASE))
    listed = cal.list_calendars()
    assert "abc123secret" not in repr(listed)
    assert listed[1] == {
        "name": "Rugby Fixtures",
        "calendar_id": BASE + "SUB-1/",
        "kind": "subscribed",
        "read_only": True,
        "publisher": "feeds.example.com",
    }


def test_feed_events_expands_recurrences():
    feed = icalendar.Calendar.from_ical(FEED)
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    end = datetime(2026, 12, 20, tzinfo=timezone.utc)
    summaries = sorted(str(e.get("summary")) for e in cal.feed_events(feed, start, end))
    assert summaries == ["Easy run", "Easy run", "Easy run", "Scotland v Somebody"]


def test_list_events_merges_feed_read_only(monkeypatch):
    monkeypatch.setenv("ICLOUD_TIMEZONE", "UTC")
    infos = [i for i in cal.parse_collections(PROPFIND, BASE) if i.read_only]
    monkeypatch.setattr(cal, "_collections", lambda: infos)
    monkeypatch.setattr(cal, "fetch_feed", lambda source: icalendar.Calendar.from_ical(FEED))
    result = cal.list_events("2026-12-10", "2026-12-14")
    assert result["count"] == 1
    event = result["events"][0]
    assert event["read_only"] is True and event["all_day"] is True
    assert event["event_id"].startswith(cal.SUBSCRIBED_PREFIX)
    assert (event["start"], event["end"]) == ("2026-12-12", "2026-12-12")


def test_failed_feed_becomes_warning(monkeypatch):
    infos = [i for i in cal.parse_collections(PROPFIND, BASE) if i.read_only]
    monkeypatch.setattr(cal, "_collections", lambda: infos)

    def boom(source):
        raise cal.CalendarError("could not download the feed (URLError)")

    monkeypatch.setattr(cal, "fetch_feed", boom)
    result = cal.list_events("2026-12-01", "2026-12-31")
    assert result["count"] == 0
    assert result["warnings"] == [{"calendar": "Rugby Fixtures", "error": "could not download the feed (URLError)"}]


def test_subscribed_events_are_read_only():
    with pytest.raises(cal.CalendarError, match="read-only"):
        cal.delete_event(cal.SUBSCRIBED_PREFIX + "match@example.com@2026-12-12")


def test_cannot_create_in_subscribed_calendar(monkeypatch):
    monkeypatch.setattr(cal, "_collections", lambda: cal.parse_collections(PROPFIND, BASE))
    with pytest.raises(cal.CalendarError, match="read-only"):
        cal.create_event("Rugby Fixtures", "x", "2026-12-01T10:00")


def test_feed_url_rejects_non_http_and_private_ips():
    with pytest.raises(cal.CalendarError, match="unsupported feed URL scheme"):
        cal._validate_feed_url("file:///etc/passwd")
    with pytest.raises(cal.CalendarError, match="non-public address"):
        cal._validate_feed_url("http://127.0.0.1/internal.ics")
    with pytest.raises(cal.CalendarError, match="non-public address"):
        cal._validate_feed_url("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(cal.CalendarError, match="non-public address"):
        cal._validate_feed_url("http://[fdaa::1]/fly-internal.ics")


def test_http_middleware_blocks_cross_origin_and_sets_security_headers():
    import asyncio
    from icloud_mcp.http import ApiKeyMiddleware

    test_key = "icmcp_" + "b" * 40
    recorded: list[dict] = []

    async def dummy_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def capture(msg):
        recorded.append(msg)

    mw = ApiKeyMiddleware(dummy_app, test_key)
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "headers": [
            (b"host", b"icloud.example.com"),
            (b"origin", b"https://evil.example.com"),
            (b"authorization", f"Bearer {test_key}".encode()),
        ],
    }
    asyncio.run(mw(scope, lambda: None, capture))
    assert recorded[0]["status"] == 403
    hdrs = dict(recorded[0]["headers"])
    assert hdrs[b"x-content-type-options"] == b"nosniff"
    assert hdrs[b"cache-control"] == b"no-store"

    recorded.clear()
    scope["headers"] = [
        (b"host", b"icloud.example.com"),
        (b"authorization", f"Bearer {test_key}".encode()),
    ]
    asyncio.run(mw(scope, lambda: None, capture))
    assert recorded[0]["status"] == 200
    hdrs = dict(recorded[0]["headers"])
    assert hdrs[b"x-content-type-options"] == b"nosniff"
    assert hdrs[b"cache-control"] == b"no-store"
    assert hdrs[b"referrer-policy"] == b"no-referrer"
