"""Run once to authorize the Google account that owns the Drive folders.

Usage:
  python app/get_refresh_token.py
or pass an OAuth Desktop client JSON path:
  python app/get_refresh_token.py "C:/path/to/client_secret.json"

The resulting values are secrets; copy them directly into the backend's local .env
and never commit or share them.
"""
import argparse
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

from app.config import settings

SCOPES = ["https://www.googleapis.com/auth/drive"]

parser = argparse.ArgumentParser(description="Get a Google Drive OAuth refresh token.")
parser.add_argument(
    "client_secret_file",
    type=Path,
    nargs="?",
    default=None,
    help="Optional path to the OAuth Desktop client JSON (defaults to GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET from .env)",
)
parser.add_argument(
    "--port",
    type=int,
    default=None,
    help="Fixed local redirect port (e.g. 8080 or 8085 for Web OAuth clients; defaults to 8085 with .env or 0 with Desktop JSON)",
)
args = parser.parse_args()

if args.client_secret_file is not None:
    if not args.client_secret_file.is_file():
        parser.error(f"OAuth client JSON not found: {args.client_secret_file}")
    flow = InstalledAppFlow.from_client_secrets_file(str(args.client_secret_file), SCOPES)
    listen_port = args.port if args.port is not None else 0
else:
    client_id = (settings.google_client_id or "").strip()
    client_secret = (settings.google_client_secret or "").strip()
    if not client_id or not client_secret:
        parser.error("Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env or pass client_secret.json")
    listen_port = args.port if args.port is not None else 8085
    redirect_uri = f"http://localhost:{listen_port}/" if listen_port else "http://localhost"
    client_config = {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [redirect_uri],
        }
    }
    flow = InstalledAppFlow.from_client_config(client_config, SCOPES)

creds = flow.run_local_server(port=listen_port, access_type="offline", prompt="consent")

if not creds.refresh_token:
    raise RuntimeError("Google did not return a refresh token. Revoke prior app access and run again.")

print("\nAdd these to your .env:\n")
print(f"GOOGLE_CLIENT_ID={creds.client_id}")
print(f"GOOGLE_CLIENT_SECRET={creds.client_secret}")
print(f"GOOGLE_REFRESH_TOKEN={creds.refresh_token}")
