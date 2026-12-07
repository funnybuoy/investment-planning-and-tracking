import hashlib
import http.server
import os
import urllib.parse
import webbrowser

import requests

from investplan import db

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_env():
    with open(os.path.join(PROJECT_ROOT, ".env")) as f:
        for line in f:
            if "=" in line:
                k, v = line.strip().split("=", 1)
                os.environ.setdefault(k, v)


def _capture_request_token(redirect_url: str) -> str:
    captured = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "request_token" in params:
                captured["request_token"] = params["request_token"][0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h2>Login captured. You can close this tab.</h2>")

        def log_message(self, format, *args):
            pass

    port = int(urllib.parse.urlparse(redirect_url).port or 80)
    server = http.server.HTTPServer(("127.0.0.1", port), Handler)
    while "request_token" not in captured:
        server.handle_request()
    return captured["request_token"]


def login_and_sync():
    """
    Runs the full Kite Connect OAuth flow (browser login -> request_token ->
    access_token -> profile), then upserts the resulting identity into the
    investplan DB via pg_db.upsert_kite_identity.

    Returns (user_id, access_token, profile_data).
    """
    _load_env()
    api_key = os.environ["KITE_API_KEY"]
    api_secret = os.environ["KITE_API_SECRET"]
    redirect_url = os.environ["KITE_REDIRECT_URL"]

    login_url = f"https://kite.zerodha.com/connect/login?api_key={api_key}&v=3"
    print(f"Opening login URL:\n{login_url}\n")
    webbrowser.open(login_url)

    print(f"Waiting for redirect on {redirect_url} ...")
    request_token = _capture_request_token(redirect_url)

    checksum = hashlib.sha256((api_key + request_token + api_secret).encode()).hexdigest()
    resp = requests.post(
        "https://api.kite.trade/session/token",
        data={"api_key": api_key, "request_token": request_token, "checksum": checksum},
    )
    resp.raise_for_status()
    access_token = resp.json()["data"]["access_token"]

    profile_resp = requests.get(
        "https://api.kite.trade/user/profile",
        headers={"Authorization": f"token {api_key}:{access_token}"},
    )
    profile_resp.raise_for_status()
    profile = profile_resp.json()["data"]

    conn = db.connect()
    user_id, created, linked_existing = db.upsert_identity(
        conn,
        provider="kite",
        provider_identifier=profile["user_id"],
        email=profile["email"],
        display_name=profile["user_name"],
    )
    conn.close()

    if created:
        print(f"Created new user (id={user_id}) for Kite account {profile['user_id']}")
    elif linked_existing:
        print(f"Linked Kite account {profile['user_id']} to existing user (id={user_id}, matched by email)")
    else:
        print(f"Kite account {profile['user_id']} already linked to user (id={user_id})")

    return user_id, access_token, profile


if __name__ == "__main__":
    user_id, access_token, profile = login_and_sync()
    print(f"\nDone. investplan user_id={user_id}")
    print(f"Kite profile: {profile}")
