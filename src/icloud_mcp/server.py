"""MCP server exposing iCloud Mail and Calendar."""

from __future__ import annotations

import functools
import os
from typing import Annotated, Any, Callable, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import calendar as cal
from . import mail
from .config import CredentialsMissing

server = MCPServer(
    name="icloud",
    instructions=(
        "Access to the user's iCloud Mail and iCloud Calendar. "
        "Times are ISO 8601; times without an offset are the user's local time. "
        "Mail messages are addressed by (mailbox, uid) from icloud_search_messages; "
        "calendar events by event_id from icloud_list_events. "
        "Prefer icloud_create_draft over icloud_send_message unless the user clearly asked to send, "
        "and confirm recipients and content before sending or deleting."
    ),
)

F = TypeVar("F", bound=Callable[..., Any])

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)


def _errors(fn: F) -> F:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except (cal.CalendarError, mail.MailError, CredentialsMissing) as exc:
            raise ToolError(str(exc)) from exc

    return wrapper  # type: ignore[return-value]


Uids = Annotated[list[int], Field(min_length=1, max_length=500, description="Message UIDs from icloud_search_messages.")]
Mailbox = Annotated[str, Field(description="Mailbox name, e.g. 'INBOX', 'Archive', 'Sent Messages'. See icloud_list_mailboxes.")]
Addresses = Annotated[list[str], Field(description="Email addresses, e.g. ['Jane <jane@example.com>'].")]


# =========================================================================== mail


@server.tool(name="icloud_list_mailboxes", annotations=READ)
@_errors
def icloud_list_mailboxes() -> list[dict[str, Any]]:
    """List iCloud Mail mailboxes with total and unread message counts."""
    return mail.list_mailboxes()


@server.tool(name="icloud_search_messages", annotations=READ)
@_errors
def icloud_search_messages(
    mailbox: Mailbox = "INBOX",
    from_address: Annotated[str | None, Field(description="Substring of the From header.")] = None,
    to_address: Annotated[str | None, Field(description="Substring of the To header.")] = None,
    subject: Annotated[str | None, Field(description="Substring of the subject.")] = None,
    text: Annotated[str | None, Field(description="Substring anywhere in headers or body.")] = None,
    since: Annotated[str | None, Field(description="On or after this date, YYYY-MM-DD.")] = None,
    before: Annotated[str | None, Field(description="Before this date, YYYY-MM-DD.")] = None,
    unseen_only: bool = False,
    flagged_only: bool = False,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    offset: Annotated[int, Field(ge=0)] = 0,
) -> dict[str, Any]:
    """Search one mailbox and return message summaries (newest first) with uid, sender, subject, date and flags.

    With no filters it lists the most recent messages. Use offset/has_more to page.
    """
    return mail.search_messages(
        mailbox, from_address, to_address, subject, text, since, before, unseen_only, flagged_only, limit, offset
    )


@server.tool(name="icloud_get_message", annotations=READ)
@_errors
def icloud_get_message(
    uid: Annotated[int, Field(description="Message UID from icloud_search_messages.")],
    mailbox: Mailbox = "INBOX",
    max_chars: Annotated[int, Field(ge=500, le=200000, description="Truncate the body to this many characters.")] = 20000,
    mark_read: Annotated[bool, Field(description="Mark the message as read. Default leaves it unread.")] = False,
) -> dict[str, Any]:
    """Read one message: headers, body as text (HTML converted), and the attachment list."""
    return mail.get_message(uid, mailbox, max_chars, mark_read)


@server.tool(name="icloud_create_draft", annotations=WRITE)
@_errors
def icloud_create_draft(
    to: Addresses,
    subject: Annotated[str, Field(description="Subject. Leave empty when replying to reuse 'Re: <original>'.")],
    body: Annotated[str, Field(description="Plain-text body.")],
    cc: Addresses | None = None,
    bcc: Addresses | None = None,
    reply_to_uid: Annotated[int | None, Field(description="UID of a message this replies to (threads the draft).")] = None,
    reply_mailbox: Mailbox = "INBOX",
) -> dict[str, Any]:
    """Save a plain-text draft to the iCloud Drafts mailbox without sending it."""
    return mail.create_draft(to, subject, body, cc, bcc, reply_to_uid, reply_mailbox)


@server.tool(name="icloud_send_message", annotations=DESTRUCTIVE)
@_errors
def icloud_send_message(
    to: Addresses,
    subject: Annotated[str, Field(description="Subject. Leave empty when replying to reuse 'Re: <original>'.")],
    body: Annotated[str, Field(description="Plain-text body.")],
    cc: Addresses | None = None,
    bcc: Addresses | None = None,
    reply_to_uid: Annotated[int | None, Field(description="UID of a message this replies to (threads the reply).")] = None,
    reply_mailbox: Mailbox = "INBOX",
) -> dict[str, Any]:
    """Send a plain-text email from the user's iCloud address. Cannot be undone: confirm with the user first."""
    return mail.send_message(to, subject, body, cc, bcc, reply_to_uid, reply_mailbox)


@server.tool(name="icloud_move_messages", annotations=WRITE)
@_errors
def icloud_move_messages(
    uids: Uids,
    from_mailbox: Mailbox,
    to_mailbox: Annotated[str, Field(description="Destination mailbox. Use 'Deleted Messages' to trash, 'Archive' to archive.")],
) -> dict[str, Any]:
    """Move messages between mailboxes (also how to archive or trash them; nothing is permanently deleted)."""
    return mail.move_messages(uids, from_mailbox, to_mailbox)


@server.tool(name="icloud_set_flags", annotations=WRITE)
@_errors
def icloud_set_flags(
    uids: Uids,
    mailbox: Mailbox,
    seen: Annotated[bool | None, Field(description="True = mark read, False = mark unread.")] = None,
    flagged: Annotated[bool | None, Field(description="True = flag, False = unflag.")] = None,
) -> dict[str, Any]:
    """Mark messages read/unread and/or flagged/unflagged."""
    return mail.set_flags(uids, mailbox, seen, flagged)


# =========================================================================== calendar


@server.tool(name="icloud_list_calendars", annotations=READ)
@_errors
def icloud_list_calendars() -> list[dict[str, Any]]:
    """List the user's iCloud calendars: their own and shared ones (kind 'calendar'), plus calendars they
    subscribe to such as sports fixtures or app feeds (kind 'subscribed', read-only)."""
    return cal.list_calendars()


@server.tool(name="icloud_list_events", annotations=READ)
@_errors
def icloud_list_events(
    start: Annotated[str, Field(description="Range start, ISO 8601, e.g. '2026-12-01' or '2026-12-01T09:00'.")],
    end: Annotated[str, Field(description="Range end (exclusive), ISO 8601. Max one year after start.")],
    calendar: Annotated[str | None, Field(description="Calendar name or calendar_id. Omit for all calendars.")] = None,
    query: Annotated[str | None, Field(description="Only events whose summary, location or description contain this text.")] = None,
    limit: Annotated[int, Field(ge=1, le=500)] = 100,
    include_subscribed: Annotated[bool, Field(description="Include subscribed (read-only) calendars when no calendar is given.")] = True,
) -> dict[str, Any]:
    """List events in a time range across calendars, recurring events expanded into occurrences, sorted by start.

    Includes subscribed calendars (marked read_only). All-day events report `end` as the last day inclusive.
    If a subscribed feed cannot be fetched, its error is listed under `warnings` and the rest still return.
    """
    return cal.list_events(start, end, calendar, query, limit, include_subscribed)


@server.tool(name="icloud_create_event", annotations=WRITE)
@_errors
def icloud_create_event(
    calendar: Annotated[str, Field(description="Calendar name or calendar_id (not a subscribed calendar).")],
    summary: Annotated[str, Field(description="Event title.")],
    start: Annotated[str, Field(description="ISO 8601 start; a date (YYYY-MM-DD) when all_day.")],
    end: Annotated[str | None, Field(description="ISO 8601 end. Default: 1 hour after start; for all_day, the last day (inclusive), default same day.")] = None,
    all_day: bool = False,
    location: str | None = None,
    description: str | None = None,
    alert_minutes_before: Annotated[int | None, Field(ge=0, le=40320, description="Add a notification this many minutes before.")] = None,
) -> dict[str, Any]:
    """Create an event in an iCloud calendar."""
    return cal.create_event(calendar, summary, start, end, all_day, location, description, alert_minutes_before)


@server.tool(name="icloud_update_event", annotations=WRITE)
@_errors
def icloud_update_event(
    event_id: Annotated[str, Field(description="event_id from icloud_list_events.")],
    summary: str | None = None,
    start: Annotated[str | None, Field(description="New start. If end is omitted the duration is kept.")] = None,
    end: str | None = None,
    all_day: bool | None = None,
    location: Annotated[str | None, Field(description="New location; empty string clears it.")] = None,
    description: Annotated[str | None, Field(description="New notes; empty string clears it.")] = None,
) -> dict[str, Any]:
    """Change fields of an event; omitted fields stay as they are. For a recurring event this edits the whole series."""
    return cal.update_event(event_id, summary, start, end, all_day, location, description)


@server.tool(name="icloud_delete_event", annotations=DESTRUCTIVE)
@_errors
def icloud_delete_event(
    event_id: Annotated[str, Field(description="event_id from icloud_list_events.")],
) -> dict[str, Any]:
    """Delete an event (for a recurring event, the whole series). Confirm with the user first."""
    return cal.delete_event(event_id)


# Sending can be switched off (the hosted deployment does), leaving drafts as the way to compose mail.
if os.environ.get("ICLOUD_ALLOW_SEND", "true").strip().lower() in ("0", "false", "no", "off"):
    server.remove_tool("icloud_send_message")
