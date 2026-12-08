import base64
import os
import socket
import ssl
import time

import pikepdf
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


def get_service(token_path="token.json"):
    creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return build("gmail", "v1", credentials=creds)


def get_service_for_user(refresh_token: str, client_id: str, client_secret: str,
                          token_uri: str = "https://oauth2.googleapis.com/token"):
    """
    Builds a service straight from a DB-stored refresh token — for any user
    onboarded through the web OAuth flow, where there's no per-user local
    token.json (that file only ever holds one account's credentials, which
    is exactly the limitation the web flow exists to get past). The
    client_id/secret must be the ones that issued this refresh_token — a
    refresh token minted under one OAuth client can't be refreshed with a
    different client's credentials.
    """
    creds = Credentials(
        token=None, refresh_token=refresh_token, token_uri=token_uri,
        client_id=client_id, client_secret=client_secret, scopes=SCOPES,
    )
    creds.refresh(Request())
    return build("gmail", "v1", credentials=creds)


def _execute_with_retry(request, retries=5):
    """
    Runs a googleapiclient request's .execute(), retrying with backoff on
    both Gmail's per-minute quota errors and transient network errors —
    applies to every Gmail API call in this module (confirmed necessary on
    both the list-based search and the per-message get: a ~300-message
    corporate-actions scan hit a 403 rateLimitExceeded, a ~300-message Coin
    scan hit a bare TimeoutError reading the TLS socket, and a holdings-
    accuracy investigation hit rateLimitExceeded on search_all specifically
    — none of these should abandon the whole run).
    """
    for attempt in range(retries):
        try:
            return request.execute()
        except HttpError as e:
            if "rateLimitExceeded" not in str(e) and "Quota exceeded" not in str(e):
                raise
            if attempt == retries - 1:
                raise
            time.sleep(5 * (attempt + 1))
        except (TimeoutError, ConnectionError, socket.error, ssl.SSLError):
            if attempt == retries - 1:
                raise
            time.sleep(5 * (attempt + 1))


def search_all(service, query: str) -> list[str]:
    """Full pagination — returns every matching message id, not just the first page."""
    ids = []
    page_token = None
    while True:
        response = _execute_with_retry(
            service.users().messages().list(userId="me", q=query, maxResults=500, pageToken=page_token)
        )
        ids.extend(m["id"] for m in response.get("messages", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return ids


def get_message_body(service, message_id: str):
    """Returns (headers, plain_text_or_None, html_or_None) for a message."""
    full = _execute_with_retry(service.users().messages().get(userId="me", id=message_id, format="full"))

    def walk(payload):
        texts = []
        mime = payload.get("mimeType", "")
        body = payload.get("body", {})
        if body.get("data"):
            decoded = base64.urlsafe_b64decode(body["data"]).decode("utf-8", errors="replace")
            texts.append((mime, decoded))
        for part in payload.get("parts", []) or []:
            texts.extend(walk(part))
        return texts

    headers = {h["name"]: h["value"] for h in full["payload"].get("headers", [])}
    parts = walk(full["payload"])
    plain = next((t for m, t in parts if m == "text/plain"), None)
    html = next((t for m, t in parts if m == "text/html"), None)
    return headers, plain, html


def download_pdf_attachment(service, message_id: str, dest_dir: str) -> str:
    """Downloads the first PDF attachment on a message. Returns the local file path."""
    full = service.users().messages().get(userId="me", id=message_id, format="full").execute()
    pdf_part = next(
        (p for p in full["payload"].get("parts", []) if p.get("filename", "").endswith(".pdf")),
        None,
    )
    if pdf_part is None:
        raise ValueError(f"No PDF attachment found on message {message_id}")

    attachment_id = pdf_part["body"]["attachmentId"]
    attachment = service.users().messages().attachments().get(
        userId="me", messageId=message_id, id=attachment_id
    ).execute()
    data = base64.urlsafe_b64decode(attachment["data"])

    path = os.path.join(dest_dir, f"{message_id}.pdf")
    with open(path, "wb") as f:
        f.write(data)
    return path


def decrypt_pdf(raw_path: str, password: str, dest_dir: str) -> str:
    message_id = os.path.splitext(os.path.basename(raw_path))[0]
    dec_path = os.path.join(dest_dir, f"{message_id}_dec.pdf")
    pdf = pikepdf.open(raw_path, password=password)
    pdf.save(dec_path)
    return dec_path
