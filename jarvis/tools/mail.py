"""Gmail over IMAP with an app password. Jarvis can read mail and save drafts; it never sends."""
import email
import imaplib
import os
import time
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import parseaddr

from .registry import tool

HOST = "imap.gmail.com"


def _conn() -> imaplib.IMAP4_SSL:
    user, pw = os.getenv("GMAIL_ADDRESS"), os.getenv("GMAIL_APP_PASSWORD")
    if not user or not pw:
        raise RuntimeError("Email isn't set up. Add GMAIL_ADDRESS and GMAIL_APP_PASSWORD to .env (see README).")
    m = imaplib.IMAP4_SSL(HOST)
    m.login(user, pw.replace(" ", ""))
    return m


def _h(v) -> str:
    return str(make_header(decode_header(v or "")))


def _body(msg: email.message.Message) -> str:
    part = msg.get_body(preferencelist=("plain", "html")) if hasattr(msg, "get_body") else None
    if part is None:
        for p in msg.walk():
            if p.get_content_type() == "text/plain":
                part = p
                break
    if part is None:
        return ""
    text = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
    if part.get_content_type() == "text/html":
        import re
        text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(text.split())


@tool("List recent emails in the Gmail inbox. Returns id, sender, subject, date.",
      {"unread_only": {"type": "boolean"}, "limit": {"type": "integer", "description": "Max messages, e.g. 10"}})
def list_emails(unread_only: bool, limit: int) -> str:
    m = _conn()
    try:
        m.select("INBOX", readonly=True)
        _, data = m.uid("search", None, "UNSEEN" if unread_only else "ALL")
        uids = data[0].split()[-max(1, min(limit, 25)):][::-1]
        rows = []
        for uid in uids:
            _, d = m.uid("fetch", uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            h = email.message_from_bytes(d[0][1])
            name, addr = parseaddr(_h(h["From"]))
            rows.append(f"id={uid.decode()} | {name or addr} <{addr}> | {_h(h['Subject'])} | {h['Date']}")
        return "\n".join(rows) or "No emails."
    finally:
        m.logout()


@tool("Read one email by id (from list_emails). Doesn't mark it read.", {"id": {"type": "string"}})
def read_email(id: str) -> str:
    m = _conn()
    try:
        m.select("INBOX", readonly=True)
        _, d = m.uid("fetch", id, "(BODY.PEEK[])")
        msg = email.message_from_bytes(d[0][1], policy=email.policy.default)
        return (f"From: {msg['From']}\nTo: {msg['To']}\nDate: {msg['Date']}\nSubject: {msg['Subject']}\n\n"
                + _body(msg)[:6000])
    finally:
        m.logout()


@tool("Save an email as a Gmail draft for the user to review and send. Never sends.",
      {"to": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"}})
def draft_email(to: str, subject: str, body: str) -> str:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = os.getenv("GMAIL_ADDRESS"), to, subject
    msg.set_content(body)
    m = _conn()
    try:
        typ, _ = m.append('"[Gmail]/Drafts"', "\\Draft", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
        if typ != "OK":
            raise RuntimeError("Gmail rejected the draft.")
        return f"Draft to {to} saved in Gmail Drafts."
    finally:
        m.logout()


import email.policy  # noqa: E402  (used in read_email)
