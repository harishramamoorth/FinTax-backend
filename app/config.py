from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str
    drive_root_folder_id: str  # ID of "02_Project_Two_Project"
    timezone: str = "Asia/Kolkata"
    max_upload_mb: int = 25

    # Option A: service account (only works with a Shared Drive / Google Workspace)
    google_service_account_file: str | None = None

    # Option B: OAuth user credentials (works with a normal Google account / My Drive)
    google_client_id: str | None = None
    google_client_secret: str | None = None
    google_refresh_token: str | None = None


settings = Settings()