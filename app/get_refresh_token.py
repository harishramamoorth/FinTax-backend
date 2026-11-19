"""Run once to authorize the Google account that owns the Drive folders.

Pass the downloaded OAuth client JSON path as the first argument:

  python app/get_refresh_token.py "C:/path/to/client_secret.json"

Use an OAuth client of type "Desktop app". The resulting values are secrets;
copy them directly into the backend's local .env and never commit or share them.
"""
import argparse
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/drive"]

parser = argparse.ArgumentParser(description="Get a Google Drive OAuth refresh token.")
parser.add_argument("client_secret_file", type=Path, help="Path to the OAuth Desktop client JSON")
args = parser.parse_args()

if not args.client_secret_file.is_file():
    parser.error(f"OAuth client JSON not found: {args.client_secret_file}")

flow = InstalledAppFlow.from_client_secrets_file(str(args.client_secret_file), SCOPES)
creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")

if not creds.refresh_token:
    raise RuntimeError("Google did not return a refresh token. Revoke prior app access and run again.")

print("\nAdd these to your .env:\n")
print(f"GOOGLE_CLIENT_ID={creds.client_id}")
print(f"GOOGLE_CLIENT_SECRET={creds.client_secret}")
print(f"GOOGLE_REFRESH_TOKEN={creds.refresh_token}")
