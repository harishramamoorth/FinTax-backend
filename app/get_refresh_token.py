"""
Run ONCE to get a refresh token for your Google account.

  pip install google-auth-oauthlib
  python get_refresh_token.py

Needs client_secret.json (OAuth client of type "Desktop app") in the same folder.
A browser window opens - sign in with the Google account that owns the Drive folders.
"""
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/drive"]

flow = InstalledAppFlow.from_client_secrets_file("client_secret.json", SCOPES)
creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")

print("\nAdd these to your .env:\n")
print(f"GOOGLE_CLIENT_ID={creds.client_id}")
print(f"GOOGLE_CLIENT_SECRET={creds.client_secret}")
print(f"GOOGLE_REFRESH_TOKEN={creds.refresh_token}")