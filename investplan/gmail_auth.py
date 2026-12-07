import os

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from investplan import db

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN_PATH = os.path.join(PROJECT_ROOT, "token.json")
CREDENTIALS_PATH = os.path.join(PROJECT_ROOT, "credentials.json")


def _get_credentials():
    creds = (
        Credentials.from_authorized_user_file(TOKEN_PATH, SCOPES)
        if os.path.exists(TOKEN_PATH)
        else None
    )

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception:
                creds = None  # refresh token dead (e.g. 7-day Testing-mode expiry) -> fall through to fresh login

        if not creds or not creds.valid:
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_PATH, SCOPES)
            creds = flow.run_local_server(port=8080, open_browser=False)

        with open(TOKEN_PATH, "w") as f:
            f.write(creds.to_json())

    return creds


def login_and_sync():
    """
    Runs the Gmail OAuth flow (reusing a cached token.json if still valid,
    otherwise a fresh browser login), fetches the authenticated account's
    email, upserts the resulting identity + stores the refresh token.

    Returns (user_id, email).
    """
    creds = _get_credentials()
    service = build("gmail", "v1", credentials=creds)
    profile = service.users().getProfile(userId="me").execute()
    email = profile["emailAddress"]

    conn = db.connect()
    user_id, created, linked_existing = db.upsert_identity(
        conn,
        provider="google",
        provider_identifier=email,
        email=email,
        display_name=None,
    )
    db.upsert_gmail_credentials(conn, user_id, creds.refresh_token)
    conn.close()

    if created:
        print(f"Created new user (id={user_id}) for Google account {email}")
    elif linked_existing:
        print(f"Linked Google account {email} to existing user (id={user_id}, matched by email)")
    else:
        print(f"Google account {email} already linked to user (id={user_id})")

    return user_id, email


if __name__ == "__main__":
    user_id, email = login_and_sync()
    print(f"\nDone. investplan user_id={user_id}, gmail={email}")
