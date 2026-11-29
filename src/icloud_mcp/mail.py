"""iCloud Mail over IMAP (imap.mail.me.com) and SMTP (smtp.mail.me.com)."""

from __future__ import annotations

import imaplib
import os
import re
import smtplib
import time
from contextlib import contextmanager
from datetime import date
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import formataddr, getaddresses, make_msgid, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any, Iterator

from .config import load_credentials

IMAP_HOST = "imap.mail.me.com"
SMTP_HOST = "smtp.mail.me.com"
TRASH = "Deleted Messages"
SENT = "Sent Messages"
DRAFTS = "Drafts"

_SUMMARY_FIELDS = "FROM TO CC SUBJECT DATE MESSAGE-ID"


class MailError(RuntimeError):
    pass


# --------------------------------------------------------------------------- connection


@contextmanager
def imap() -> Iterator[imaplib.IMAP4_SSL]:
    creds = load_credentials()
    conn = imaplib.IMAP4_SSL(IMAP_HOST, 993, timeout=30)
    try:
        try:
            conn.login(creds.username, creds.password)
        except imaplib.IMAP4.error as exc:
            raise MailError(
                "iCloud Mail rejected the login. Check the Apple ID and app-specific password "
                "(re-run `icloud-mcp setup`)."
            ) from exc
        yield conn
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _q(mailbox: str) -> str:
    return '"' + mailbox.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _check(typ: str, data: Any, what: str) -> Any:
    if typ != "OK":
        detail = b" ".join(d for d in data if isinstance(d, bytes)).decode(errors="replace") if data else ""
        raise MailError(f"{what} failed: {detail or typ}")
    return data


def _select(conn: imaplib.IMAP4_SSL, mailbox: str, readonly: bool) -> int:
    typ, data = conn.select(_q(mailbox), readonly=readonly)
    if typ != "OK":
        raise MailError(f"Mailbox '{mailbox}' not found. Use list_mailboxes to see valid names.")
    return int(data[0] or 0)


def _uid_set(uids: list[int]) -> str:
    if not uids:
        raise MailError("No message UIDs given.")
    return ",".join(str(int(u)) for u in uids)


# --------------------------------------------------------------------------- parsing helpers


class _TextExtractor(HTMLParser):
    _BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "blockquote"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in ("script", "style", "head"):
            self._skip += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "head") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    text = "".join(parser.parts)
    text = re.sub(r"[ \t\xa0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _addresses(value: str | None) -> list[str]:
    if not value:
        return []
    return [formataddr((n, a)) if n else a for n, a in getaddresses([str(value)]) if a]


def _iso_date(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return parsedate_to_datetime(str(value)).isoformat()
    except (TypeError, ValueError):
        return str(value)


def _parse_fetch(data: list[Any]) -> list[tuple[bytes, bytes]]:
    """Return (metadata, literal) pairs from an imaplib FETCH response.

    iCloud sometimes puts items such as UID after the literal, so the trailing
    bytes element is folded back into the metadata.
    """
    out: list[tuple[bytes, bytes]] = []
    for item in data:
        if isinstance(item, tuple):
            out.append((item[0], item[1]))
        elif isinstance(item, bytes) and out and item.strip() != b")":
            meta, lit = out[-1]
            out[-1] = (meta + b" " + item, lit)
    return out


def _meta_uid(meta: bytes) -> int | None:
    m = re.search(rb"UID (\d+)", meta)
    return int(m.group(1)) if m else None


def _meta_flags(meta: bytes) -> list[str]:
    m = re.search(rb"FLAGS \(([^)]*)\)", meta)
    return m.group(1).decode().split() if m else []


def _meta_size(meta: bytes) -> int | None:
    m = re.search(rb"RFC822\.SIZE (\d+)", meta)
    return int(m.group(1)) if m else None


def _summary(uid: int, meta: bytes, header_bytes: bytes, mailbox: str) -> dict[str, Any]:
    msg = message_from_bytes(header_bytes, policy=policy.default)
    flags = _meta_flags(meta)
    return {
        "uid": uid,
        "mailbox": mailbox,
        "date": _iso_date(msg["date"]),
        "from": _addresses(msg["from"]),
        "to": _addresses(msg["to"]),
        "cc": _addresses(msg["cc"]),
        "subject": str(msg["subject"] or ""),
        "seen": "\\Seen" in flags,
        "flagged": "\\Flagged" in flags,
        "size": _meta_size(meta),
        "message_id": str(msg["message-id"] or "") or None,
    }


# --------------------------------------------------------------------------- read operations


def list_mailboxes() -> list[dict[str, Any]]:
    with imap() as conn:
        _, data = conn.list()
        boxes = []
        for line in data or []:
            if not line:
                continue
            m = re.match(rb'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$', line)
            if not m:
                continue
            name = m.group("name").decode()
            if name.startswith('"') and name.endswith('"'):
                name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            flags = m.group("flags").decode().split()
            if "\\Noselect" in flags:
                continue
            entry: dict[str, Any] = {"name": name, "special_use": [f for f in flags if f not in ("\\HasNoChildren", "\\HasChildren")]}
            typ, st = conn.status(_q(name), "(MESSAGES UNSEEN)")
            if typ == "OK" and st and st[0]:
                sm = re.search(rb"MESSAGES (\d+).*UNSEEN (\d+)", st[0])
                if sm:
                    entry["messages"] = int(sm.group(1))
                    entry["unseen"] = int(sm.group(2))
            boxes.append(entry)
        return boxes


def _imap_date(value: str) -> str:
    try:
        d = date.fromisoformat(value[:10])
    except ValueError as exc:
        raise MailError(f"Dates must be YYYY-MM-DD, got '{value}'.") from exc
    return d.strftime("%d-%b-%Y")


def _search_term(key: str, value: str) -> list[str]:
    if not value.isascii():
        raise MailError(f"Search value for {key} must be ASCII (IMAP limitation here); try a shorter ASCII fragment.")
    return [key, '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"']


def search_messages(
    mailbox: str = "INBOX",
    from_: str | None = None,
    to: str | None = None,
    subject: str | None = None,
    text: str | None = None,
    since: str | None = None,
    before: str | None = None,
    unseen_only: bool = False,
    flagged_only: bool = False,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    criteria: list[str] = []
    if from_:
        criteria += _search_term("FROM", from_)
    if to:
        criteria += _search_term("TO", to)
    if subject:
        criteria += _search_term("SUBJECT", subject)
    if text:
        criteria += _search_term("TEXT", text)
    if since:
        criteria += ["SINCE", _imap_date(since)]
    if before:
        criteria += ["BEFORE", _imap_date(before)]
    if unseen_only:
        criteria.append("UNSEEN")
    if flagged_only:
        criteria.append("FLAGGED")
    if not criteria:
        criteria = ["ALL"]

    with imap() as conn:
        _select(conn, mailbox, readonly=True)
        data = _check(*conn.uid("SEARCH", *criteria), "Search")
        uids = [int(u) for u in (data[0] or b"").split()]
        uids.sort(reverse=True)  # newest first
        page = uids[offset : offset + limit]
        messages: list[dict[str, Any]] = []
        if page:
            fetch = _check(
                *conn.uid(
                    "FETCH",
                    _uid_set(page),
                    f"(UID FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS ({_SUMMARY_FIELDS})])",
                ),
                "Fetch",
            )
            by_uid = {}
            for meta, lit in _parse_fetch(fetch):
                uid = _meta_uid(meta)
                if uid is not None:
                    by_uid[uid] = _summary(uid, meta, lit, mailbox)
            messages = [by_uid[u] for u in page if u in by_uid]
        return {
            "mailbox": mailbox,
            "total": len(uids),
            "offset": offset,
            "has_more": offset + limit < len(uids),
            "messages": messages,
        }


def _fetch_raw(conn: imaplib.IMAP4_SSL, uid: int) -> tuple[bytes, bytes]:
    fetch = _check(*conn.uid("FETCH", str(int(uid)), "(UID FLAGS RFC822.SIZE BODY.PEEK[])"), "Fetch")
    pairs = _parse_fetch(fetch)
    if not pairs:
        raise MailError(f"No message with UID {uid} in this mailbox. UIDs come from search_messages.")
    return pairs[0]


def get_message(uid: int, mailbox: str = "INBOX", max_chars: int = 20000, mark_read: bool = False) -> dict[str, Any]:
    with imap() as conn:
        _select(conn, mailbox, readonly=not mark_read)
        meta, raw = _fetch_raw(conn, uid)
        if mark_read:
            conn.uid("STORE", str(int(uid)), "+FLAGS", "(\\Seen)")
    msg = message_from_bytes(raw, policy=policy.default)
    result = _summary(uid, meta, raw, mailbox)
    body_part = msg.get_body(preferencelist=("plain", "html"))
    body = ""
    body_format = None
    if body_part is not None:
        try:
            content = body_part.get_content()
        except (LookupError, ValueError):
            content = body_part.get_payload(decode=True).decode("utf-8", errors="replace")
        if body_part.get_content_subtype() == "html":
            body, body_format = html_to_text(content), "html-as-text"
        else:
            body, body_format = content.strip(), "plain"
    truncated = len(body) > max_chars
    attachments = []
    for part in msg.iter_attachments():
        payload = part.get_payload(decode=True) or b""
        attachments.append(
            {"filename": part.get_filename(), "content_type": part.get_content_type(), "size": len(payload)}
        )
    result.update(
        {
            "reply_to": _addresses(msg["reply-to"]),
            "in_reply_to": str(msg["in-reply-to"] or "") or None,
            "body_format": body_format,
            "body": body[:max_chars],
            "body_truncated": truncated,
            "attachments": attachments,
        }
    )
    return result


# --------------------------------------------------------------------------- write operations


def _from_address() -> str:
    return os.environ.get("ICLOUD_FROM") or load_credentials().username


def _compose(
    to: list[str],
    subject: str,
    body: str,
    cc: list[str] | None,
    bcc: list[str] | None,
    reply_to_uid: int | None,
    reply_mailbox: str,
) -> EmailMessage:
    msg = EmailMessage()
    sender = _from_address()
    msg["From"] = sender
    if to:
        msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    msg["Date"] = time.strftime("%a, %d %b %Y %H:%M:%S %z")
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    if reply_to_uid is not None:
        with imap() as conn:
            _select(conn, reply_mailbox, readonly=True)
            _, raw = _fetch_raw(conn, reply_to_uid)
        original = message_from_bytes(raw, policy=policy.default)
        orig_id = str(original["message-id"] or "")
        if orig_id:
            msg["In-Reply-To"] = orig_id
            refs = str(original["references"] or "")
            msg["References"] = f"{refs} {orig_id}".strip()
        if not subject:
            orig_subject = str(original["subject"] or "")
            subject = orig_subject if orig_subject.lower().startswith("re:") else f"Re: {orig_subject}"
    msg["Subject"] = subject
    msg.set_content(body)
    return msg


def create_draft(
    to: list[str],
    subject: str,
    body: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    reply_to_uid: int | None = None,
    reply_mailbox: str = "INBOX",
) -> dict[str, Any]:
    msg = _compose(to, subject, body, cc, bcc, reply_to_uid, reply_mailbox)
    with imap() as conn:
        _check(
            *conn.append(_q(DRAFTS), "(\\Draft \\Seen)", imaplib.Time2Internaldate(time.time()), msg.as_bytes()),
            "Saving draft",
        )
    return {"saved_to": DRAFTS, "subject": str(msg["subject"]), "to": to, "message_id": str(msg["message-id"])}


def send_message(
    to: list[str],
    subject: str,
    body: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    reply_to_uid: int | None = None,
    reply_mailbox: str = "INBOX",
) -> dict[str, Any]:
    if not to:
        raise MailError("At least one 'to' recipient is required.")
    msg = _compose(to, subject, body, cc, bcc, reply_to_uid, reply_mailbox)
    creds = load_credentials()
    with smtplib.SMTP(SMTP_HOST, 587, timeout=30) as smtp:
        smtp.starttls()
        try:
            smtp.login(creds.username, creds.password)
        except smtplib.SMTPAuthenticationError as exc:
            raise MailError("iCloud SMTP rejected the login; re-run `icloud-mcp setup`.") from exc
        refused = smtp.send_message(msg)
    # iCloud SMTP does not file a copy of messages sent by third-party clients.
    saved_to_sent = False
    try:
        with imap() as conn:
            typ, _ = conn.append(_q(SENT), "(\\Seen)", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
            saved_to_sent = typ == "OK"
    except Exception:  # noqa: BLE001 - the send itself succeeded; report the filing failure
        pass
    return {
        "sent": True,
        "saved_to_sent": saved_to_sent,
        "subject": str(msg["subject"]),
        "to": to,
        "cc": cc or [],
        "bcc": bcc or [],
        "refused": {k: v[1].decode(errors="replace") for k, v in refused.items()},
        "message_id": str(msg["message-id"]),
    }


def move_messages(uids: list[int], from_mailbox: str, to_mailbox: str) -> dict[str, Any]:
    uid_set = _uid_set(uids)
    with imap() as conn:
        _select(conn, from_mailbox, readonly=False)
        typ, data = conn.uid("MOVE", uid_set, _q(to_mailbox))
        if typ != "OK":
            _check(*conn.uid("COPY", uid_set, _q(to_mailbox)), f"Copy to '{to_mailbox}'")
            _check(*conn.uid("STORE", uid_set, "+FLAGS.SILENT", "(\\Deleted)"), "Flag for removal")
            conn.expunge()
    return {"moved": len(uids), "from": from_mailbox, "to": to_mailbox}


def set_flags(uids: list[int], mailbox: str, seen: bool | None = None, flagged: bool | None = None) -> dict[str, Any]:
    if seen is None and flagged is None:
        raise MailError("Pass seen and/or flagged.")
    uid_set = _uid_set(uids)
    with imap() as conn:
        _select(conn, mailbox, readonly=False)
        for flag, value in (("\\Seen", seen), ("\\Flagged", flagged)):
            if value is not None:
                op = "+FLAGS.SILENT" if value else "-FLAGS.SILENT"
                _check(*conn.uid("STORE", uid_set, op, f"({flag})"), f"Setting {flag}")
    return {"updated": len(uids), "mailbox": mailbox, "seen": seen, "flagged": flagged}
