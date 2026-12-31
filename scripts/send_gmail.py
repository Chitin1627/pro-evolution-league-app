"""
Send an email via the Gmail API using OAuth 2.0 credentials from `.env`.

Reads `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` from `.env` (and reuses
`GOOGLE_REFRESH_TOKEN` if already present). When no valid refresh token is
available, runs a local OAuth 2.0 browser flow to authorize `gmail.send`.

Usage:
    python scripts/send_gmail.py
    python scripts/send_gmail.py --save-token
    python scripts/send_gmail.py --to priyankpatelpes@gmail.com --subject "Hello" --body "Test message"
"""

import argparse
import base64
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import secrets
import sys
from typing import Optional
from urllib.parse import parse_qs, urlparse
import webbrowser

from dotenv import load_dotenv, set_key
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

PROJECT_ROOT = Path(__file__).resolve().parent.parent

GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.send"]
GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
DEFAULT_RECIPIENT = "priyankpatelpes@gmail.com"
DEFAULT_SUBJECT = "Test Email from Gmail API"
DEFAULT_BODY = "Hello! This email was sent using the Gmail API and OAuth 2.0 credentials from .env."


def load_google_client_credentials() -> tuple[str, str]:
    """Read GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET from the environment."""
    client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise ValueError(
            "GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET must be set in .env."
        )
    return client_id, client_secret


def try_refresh_existing_credentials(
    client_id: str, client_secret: str, refresh_token: str
) -> Optional[Credentials]:
    """Attempt to build and refresh OAuth credentials from a stored refresh token."""
    if not refresh_token:
        return None

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri=GOOGLE_TOKEN_URI,
        client_id=client_id,
        client_secret=client_secret,
        scopes=GMAIL_SCOPES,
    )
    try:
        creds.refresh(GoogleAuthRequest())
        return creds
    except RefreshError as exc:
        print(
            f"Warning: Stored GOOGLE_REFRESH_TOKEN could not be refreshed ({type(exc).__name__}). "
            "Starting interactive OAuth flow...",
            file=sys.stderr,
        )
        return None


def authorize_via_local_browser(
    client_id: str,
    client_secret: str,
    port: int,
    callback_path: str,
    open_browser: bool,
) -> Credentials:
    """Run a local OAuth 2.0 web callback flow to obtain Gmail send credentials."""
    normalized_path = callback_path if callback_path.startswith("/") else f"/{callback_path}"
    redirect_uri = f"http://localhost:{port}{normalized_path}"

    client_config = {
        "web": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": GOOGLE_AUTH_URI,
            "token_uri": GOOGLE_TOKEN_URI,
            "redirect_uris": [redirect_uri],
        }
    }
    flow = Flow.from_client_config(
        client_config=client_config,
        scopes=GMAIL_SCOPES,
        redirect_uri=redirect_uri,
    )

    expected_state = secrets.token_urlsafe(32)
    auth_url, _ = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="false",
        prompt="consent",
        state=expected_state,
    )

    result: dict[str, Optional[str]] = {"code": None, "error": None}

    class OAuthCallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != normalized_path:
                self.send_response(404)
                self.end_headers()
                return

            params = parse_qs(parsed.query)
            if "error" in params:
                result["error"] = params["error"][0]
                self._respond(400, "<h2>Authorization failed. Check your terminal.</h2>")
                return

            state_val = (params.get("state") or [None])[0]
            code_val = (params.get("code") or [None])[0]
            if state_val != expected_state:
                result["error"] = "CSRF state mismatch."
                self._respond(400, "<h2>Invalid OAuth state parameter.</h2>")
                return
            if not code_val:
                result["error"] = "Missing authorization code."
                self._respond(400, "<h2>Missing authorization code.</h2>")
                return

            result["code"] = code_val
            self._respond(
                200,
                "<h2>Authorization complete! You may close this tab and return to your terminal.</h2>",
            )

        def _respond(self, status_code: int, body: str) -> None:
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))

        def log_message(self, format: str, *args: object) -> None:
            return

    print("\n=== Gmail API OAuth 2.0 Authorization ===")
    print(f"Ensure this Authorized Redirect URI is registered in Google Cloud Console:\n  {redirect_uri}\n")
    print(f"Open this URL in your browser to authorize Gmail sending:\n  {auth_url}\n")

    if open_browser:
        webbrowser.open(auth_url)

    server = HTTPServer(("127.0.0.1", port), OAuthCallbackHandler)
    try:
        while result["code"] is None and result["error"] is None:
            server.handle_request()
    finally:
        server.server_close()

    if result["error"]:
        raise RuntimeError(f"OAuth authorization failed: {result['error']}")

    flow.fetch_token(code=result["code"])
    return flow.credentials


def create_email_message(
    to_email: str,
    subject: str,
    text_body: str,
    html_body: Optional[str],
    sender_email: str,
    sender_name: str,
) -> EmailMessage:
    """Build a MIME email message, omitting From if no sender address is configured."""
    msg = EmailMessage()
    msg["Subject"] = subject
    if sender_email:
        msg["From"] = f"{sender_name} <{sender_email}>" if sender_name else sender_email
    msg["To"] = to_email
    msg.set_content(text_body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    return msg


def send_gmail_message(creds: Credentials, message: EmailMessage) -> dict:
    """Send a MIME message through the Gmail API and return the API response."""
    raw_message = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
    service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    return (
        service.users()
        .messages()
        .send(userId="me", body={"raw": raw_message})
        .execute()
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Send an email via Gmail API using GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET from .env."
    )
    parser.add_argument("--to", default=DEFAULT_RECIPIENT, help="Recipient email address.")
    parser.add_argument("--subject", default=DEFAULT_SUBJECT, help="Email subject.")
    parser.add_argument("--body", default=DEFAULT_BODY, help="Plain-text email body.")
    parser.add_argument("--html", default=None, help="Optional HTML email body.")
    parser.add_argument(
        "--from-email",
        default=None,
        help="Sender email address (defaults to GMAIL_SENDER_EMAIL in .env if set).",
    )
    parser.add_argument(
        "--from-name",
        default=None,
        help="Sender display name (defaults to GMAIL_SENDER_NAME in .env if set).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Local OAuth callback port if interactive login is needed (default: 8080).",
    )
    parser.add_argument(
        "--callback-path",
        default="/api/admin/gmail/oauth/callback",
        help="Local OAuth callback path registered in Google Cloud Console.",
    )
    parser.add_argument(
        "--save-token",
        action="store_true",
        help="Save the obtained GOOGLE_REFRESH_TOKEN back into .env for future runs.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the OAuth authorization URL instead of opening a browser.",
    )
    return parser.parse_args()


def main() -> int:
    env_path = PROJECT_ROOT / ".env"
    load_dotenv(env_path)
    args = parse_args()

    try:
        client_id, client_secret = load_google_client_credentials()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    refresh_token = os.getenv("GOOGLE_REFRESH_TOKEN", "").strip()
    creds = try_refresh_existing_credentials(client_id, client_secret, refresh_token)

    if creds is None:
        try:
            creds = authorize_via_local_browser(
                client_id=client_id,
                client_secret=client_secret,
                port=args.port,
                callback_path=args.callback_path,
                open_browser=not args.no_browser,
            )
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

        new_refresh_token = getattr(creds, "refresh_token", None)
        if args.save_token and new_refresh_token:
            set_key(str(env_path), "GOOGLE_REFRESH_TOKEN", new_refresh_token)
            print("Saved GOOGLE_REFRESH_TOKEN to .env.")

    sender_email = (
        args.from_email.strip()
        if args.from_email is not None
        else os.getenv("GMAIL_SENDER_EMAIL", "").strip()
    )
    sender_name = (
        args.from_name.strip()
        if args.from_name is not None
        else os.getenv("GMAIL_SENDER_NAME", "").strip()
    )

    msg = create_email_message(
        to_email=args.to.strip(),
        subject=args.subject,
        text_body=args.body,
        html_body=args.html,
        sender_email=sender_email,
        sender_name=sender_name,
    )

    try:
        response = send_gmail_message(creds, msg)
    except HttpError as exc:
        status_code = getattr(getattr(exc, "resp", None), "status", "unknown")
        print(f"ERROR: Gmail API request failed (HTTP {status_code}): {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"ERROR: Failed to send email: {exc}", file=sys.stderr)
        return 1

    print(f"Email sent successfully to {args.to.strip()} (Gmail message ID: {response.get('id')}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
