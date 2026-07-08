"""
PETER Gmail Plugin — v1
========================
Read and send emails via Gmail API (OAuth2).

Setup (one-time):
  1. Go to https://console.cloud.google.com
  2. Create a project → Enable Gmail API
  3. Create OAuth2 credentials (Desktop App)
  4. Download client_secret.json → place at ~/.peter/credentials/gmail_client.json
  5. Run PETER and say "list inbox" — browser opens for Google auth
  6. Token saved to ~/.peter/credentials/gmail_token.json

Actions: list_inbox, read_email, search_emails, send_email, get_drafts
"""
from __future__ import annotations
import asyncio
import base64
import json
import logging
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from pathlib import Path

from peter.plugins.base import Capability, ExecutionResult, PeterPlugin

logger = logging.getLogger("peter.plugins.gmail")

CREDS_DIR    = Path.home() / ".peter" / "credentials"
CLIENT_FILE  = CREDS_DIR / "gmail_client.json"
TOKEN_FILE   = CREDS_DIR / "gmail_token.json"
SCOPES       = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.compose",
]


# ── Auth helpers ──────────────────────────────────────────────────────────────

def _get_service():
    """Return an authenticated Gmail service. Blocks — call via to_thread."""
    try:
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError:
        raise RuntimeError(
            "Run: pip install google-auth-oauthlib google-api-python-client"
        )

    creds = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not CLIENT_FILE.exists():
                raise FileNotFoundError(
                    f"Gmail client secret not found at {CLIENT_FILE}. "
                    "Download it from Google Cloud Console."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_FILE), SCOPES)
            creds = flow.run_local_server(port=0)

        CREDS_DIR.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(creds.to_json())

    return build("gmail", "v1", credentials=creds)


def _parse_message(msg: dict, full: bool = False) -> dict:
    headers = {h["name"].lower(): h["value"]
               for h in msg.get("payload", {}).get("headers", [])}
    result = {
        "id":      msg["id"],
        "subject": headers.get("subject", "(no subject)"),
        "from":    headers.get("from", ""),
        "to":      headers.get("to", ""),
        "date":    headers.get("date", ""),
        "snippet": msg.get("snippet", ""),
    }
    if full:
        body = ""
        payload = msg.get("payload", {})
        if payload.get("body", {}).get("data"):
            body = base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")
        else:
            for part in payload.get("parts", []):
                if part.get("mimeType") == "text/plain" and part.get("body", {}).get("data"):
                    body = base64.urlsafe_b64decode(part["body"]["data"]).decode("utf-8", errors="replace")
                    break
        result["body"] = body[:4000]
    return result


# ── Sync workers ──────────────────────────────────────────────────────────────

def _list_inbox_sync(max_results: int, label: str) -> list[dict]:
    svc  = _get_service()
    resp = svc.users().messages().list(
        userId="me", labelIds=[label], maxResults=max_results
    ).execute()
    msgs = resp.get("messages", [])
    out  = []
    for m in msgs:
        full = svc.users().messages().get(userId="me", id=m["id"], format="metadata",
                                           metadataHeaders=["Subject","From","Date"]).execute()
        out.append(_parse_message(full))
    return out


def _read_email_sync(email_id: str) -> dict:
    svc = _get_service()
    msg = svc.users().messages().get(userId="me", id=email_id, format="full").execute()
    return _parse_message(msg, full=True)


def _search_sync(query: str, max_results: int) -> list[dict]:
    svc  = _get_service()
    resp = svc.users().messages().list(
        userId="me", q=query, maxResults=max_results
    ).execute()
    msgs = resp.get("messages", [])
    out  = []
    for m in msgs:
        full = svc.users().messages().get(userId="me", id=m["id"], format="metadata",
                                           metadataHeaders=["Subject","From","Date"]).execute()
        out.append(_parse_message(full))
    return out


def _send_sync(to: str, subject: str, body: str, cc: str | None, reply_to_id: str | None) -> dict:
    svc = _get_service()

    if reply_to_id:
        orig = svc.users().messages().get(userId="me", id=reply_to_id, format="metadata",
                                           metadataHeaders=["Subject","Message-ID","References"]).execute()
        hdrs = {h["name"].lower(): h["value"]
                for h in orig.get("payload", {}).get("headers", [])}
        thread_id = orig.get("threadId")
        refs = hdrs.get("references", "") + " " + hdrs.get("message-id", "")
        msg  = MIMEText(body)
        msg["to"]          = to
        msg["subject"]     = "Re: " + hdrs.get("subject", subject)
        msg["references"]  = refs.strip()
        msg["in-reply-to"] = hdrs.get("message-id", "")
        if cc:
            msg["cc"] = cc
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        result = svc.users().messages().send(
            userId="me", body={"raw": raw, "threadId": thread_id}
        ).execute()
    else:
        msg = MIMEMultipart()
        msg["to"]      = to
        msg["subject"] = subject
        if cc:
            msg["cc"] = cc
        msg.attach(MIMEText(body, "plain"))
        raw    = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        result = svc.users().messages().send(
            userId="me", body={"raw": raw}
        ).execute()

    return {"id": result["id"], "thread_id": result.get("threadId")}


def _get_drafts_sync(max_results: int) -> list[dict]:
    svc   = _get_service()
    resp  = svc.users().drafts().list(userId="me", maxResults=max_results).execute()
    drafts = resp.get("drafts", [])
    out   = []
    for d in drafts:
        full = svc.users().drafts().get(userId="me", id=d["id"]).execute()
        msg  = full.get("message", {})
        out.append({**_parse_message(msg), "draft_id": d["id"]})
    return out


# ── Plugin ────────────────────────────────────────────────────────────────────

class GmailPlugin(PeterPlugin):
    name        = "gmail"
    version     = "1.0.0"
    description = "Read and send emails via Gmail API. OAuth2 — setup required once."

    capabilities = [
        Capability(
            action="list_inbox",
            description="List recent emails in inbox",
            required_params=[],
            optional_params=["max_results", "label"],
            example_phrases=["check my email", "show inbox", "any new emails"],
            risk_level="low",
        ),
        Capability(
            action="read_email",
            description="Read the full body of a specific email by ID",
            required_params=["email_id"],
            example_phrases=["read email abc123", "open that email"],
            risk_level="low",
        ),
        Capability(
            action="search_emails",
            description="Search emails by keyword, sender, date, etc.",
            required_params=["query"],
            optional_params=["max_results"],
            example_phrases=[
                "search emails from rahul", "find email about invoice",
                "emails with attachment this week",
            ],
            risk_level="low",
        ),
        Capability(
            action="send_email",
            description="Send an email. Always requires confirmation.",
            required_params=["to", "subject", "body"],
            optional_params=["cc", "reply_to_id"],
            example_phrases=["send email to priya about the meeting", "reply to that email"],
            risk_level="high",
        ),
        Capability(
            action="get_drafts",
            description="List saved email drafts",
            required_params=[],
            optional_params=["max_results"],
            example_phrases=["show my drafts", "list email drafts"],
            risk_level="low",
        ),
    ]

    async def _list_inbox(self, p: dict) -> ExecutionResult:
        max_r = int(p.get("max_results", 10))
        label = p.get("label", "INBOX").upper()
        try:
            emails = await asyncio.to_thread(_list_inbox_sync, max_r, label)
            return ExecutionResult.ok(message=f"{len(emails)} email(s)", emails=emails)
        except FileNotFoundError as e:
            return ExecutionResult.fail(str(e))
        except RuntimeError as e:
            return ExecutionResult.fail(str(e))
        except Exception as e:
            return ExecutionResult.fail(f"Gmail error: {e}")

    async def _read_email(self, p: dict) -> ExecutionResult:
        try:
            email = await asyncio.to_thread(_read_email_sync, p["email_id"])
            return ExecutionResult.ok(message=f"Email: {email['subject']}", email=email)
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def _search_emails(self, p: dict) -> ExecutionResult:
        max_r = int(p.get("max_results", 10))
        try:
            emails = await asyncio.to_thread(_search_sync, p["query"], max_r)
            if not emails:
                return ExecutionResult.fail(f"No emails found for '{p['query']}'")
            return ExecutionResult.ok(message=f"{len(emails)} result(s)", emails=emails)
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def _send_email(self, p: dict) -> ExecutionResult:
        try:
            result = await asyncio.to_thread(
                _send_sync, p["to"], p["subject"], p["body"],
                p.get("cc"), p.get("reply_to_id")
            )
            return ExecutionResult.ok(
                message=f"Email sent to {p['to']}", **result
            )
        except Exception as e:
            return ExecutionResult.fail(f"Send failed: {e}")

    async def _get_drafts(self, p: dict) -> ExecutionResult:
        max_r = int(p.get("max_results", 5))
        try:
            drafts = await asyncio.to_thread(_get_drafts_sync, max_r)
            return ExecutionResult.ok(message=f"{len(drafts)} draft(s)", drafts=drafts)
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def execute(self, action: str, params: dict) -> ExecutionResult:
        h = {
            "list_inbox":    self._list_inbox,
            "read_email":    self._read_email,
            "search_emails": self._search_emails,
            "send_email":    self._send_email,
            "get_drafts":    self._get_drafts,
        }.get(action)
        return await h(params) if h else ExecutionResult.fail(f"Unknown action '{action}'")