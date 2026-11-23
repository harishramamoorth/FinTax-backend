import os
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

_CURRENT_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = _CURRENT_DIR.parent
_ENV_PATH = _BACKEND_DIR / ".env"
_ALT_ENV_PATH = _BACKEND_DIR.parent / ".env"

env_file_to_use = str(_ENV_PATH) if _ENV_PATH.exists() else (str(_ALT_ENV_PATH) if _ALT_ENV_PATH.exists() else ".env")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=env_file_to_use, extra="ignore")

    database_url: str = "sqlite:///fintax.db"
    drive_root_folder_id: str = "1gNpZBYmwJcgBWYbNVNwLDqGY2KmrQBqC"  # ID of "02_Project_Two_Project"
    timezone: str = "Asia/Kolkata"
    max_upload_mb: int = 25

    # Option A: service account (only works with a Shared Drive / Google Workspace)
    google_service_account_file: str | None = None

    # Option B: OAuth user credentials (works with a normal Google account / My Drive)
    google_client_id: str | None = None
    google_client_secret: str | None = None
    google_refresh_token: str | None = None


settings = Settings()
