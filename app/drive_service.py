import io
import socket
import threading
from typing import BinaryIO, Iterator

socket.setdefaulttimeout(30)

from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload

from .config import settings

SCOPES = ["https://www.googleapis.com/auth/drive"]
FOLDER_MIME = "application/vnd.google-apps.folder"
CATEGORIES = ["Payroll", "Accounting", "Correspondence", "Formation"]


class DriveService:
    def __init__(self) -> None:
        self._creds = self._build_creds()
        self._cache: dict[tuple[str, str], str] = {}  # (parent_id, name) -> folder_id
        self._lock = threading.Lock()
        self._upload_slots = threading.BoundedSemaphore(5)  # max 5 parallel uploads

    @staticmethod
    def _build_creds():
        # OAuth user credentials take priority (files count against YOUR Drive storage)
        if settings.google_refresh_token:
            return Credentials(
                token=None,
                refresh_token=settings.google_refresh_token,
                token_uri="https://oauth2.googleapis.com/token",
                client_id=settings.google_client_id,
                client_secret=settings.google_client_secret,
                scopes=SCOPES,
            )
        if settings.google_service_account_file:
            return service_account.Credentials.from_service_account_file(
                settings.google_service_account_file, scopes=SCOPES
            )
        raise RuntimeError("Set GOOGLE_REFRESH_TOKEN (OAuth) or GOOGLE_SERVICE_ACCOUNT_FILE")

    def _svc(self):
        # googleapiclient clients are not thread-safe -> build one per call
        return build("drive", "v3", credentials=self._creds, cache_discovery=False)

    # ---------- folders ----------
    def _get_or_create_folder(self, svc, name: str, parent_id: str) -> str:
        key = (parent_id, name)
        if key in self._cache:
            return self._cache[key]

        safe = name.replace("\\", "\\\\").replace("'", "\\'")
        q = (
            f"name = '{safe}' and '{parent_id}' in parents "
            f"and mimeType = '{FOLDER_MIME}' and trashed = false"
        )
        res = svc.files().list(
            q=q, fields="files(id)", pageSize=1,
            supportsAllDrives=True, includeItemsFromAllDrives=True,
        ).execute(num_retries=5)
        files = res.get("files", [])

        if files:
            folder_id = files[0]["id"]
        else:
            folder_id = svc.files().create(
                body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
                fields="id", supportsAllDrives=True,
            ).execute(num_retries=5)["id"]

        self._cache[key] = folder_id
        return folder_id

    def ensure_path(self, parts: list[str]) -> str:
        """Create/find root/<parts...> and return the last folder's ID."""
        svc = self._svc()
        with self._lock:  # prevents duplicate folders from concurrent uploads
            parent = settings.drive_root_folder_id
            for part in parts:
                parent = self._get_or_create_folder(svc, part, parent)
            return parent

    def init_year(self, client_folder: str, year: int) -> int:
        """Pre-create Category/01..12 + 00_CSV folders for a client-year. Returns folder count."""
        count = 0
        for cat in CATEGORIES:
            # Top-level CSV folder for category
            self.ensure_path(["clientauth", client_folder, str(year), cat, "00_CSV"])
            count += 1
            for m in range(1, 13):
                month_str = f"{m:02d}"
                # Month folder
                self.ensure_path(["clientauth", client_folder, str(year), cat, month_str])
                count += 1
                # Month-level 00_CSV folder inside each month
                self.ensure_path(["clientauth", client_folder, str(year), cat, month_str, "00_CSV"])
                count += 1
        return count

    # ---------- files ----------
    def upload(self, folder_id: str, filename: str, fileobj: BinaryIO, mime: str, size: int) -> str:
        fileobj.seek(0)
        media = MediaIoBaseUpload(fileobj, mimetype=mime, resumable=size > 5 * 1024 * 1024)
        with self._upload_slots:
            created = self._svc().files().create(
                body={"name": filename, "parents": [folder_id]},
                media_body=media, fields="id", supportsAllDrives=True,
            ).execute(num_retries=5)
        return created["id"]

    def stream(self, drive_file_id: str, chunk_size: int = 1024 * 1024) -> Iterator[bytes]:
        svc = self._svc()
        # fail early (before response headers go out) if the file is missing
        svc.files().get(fileId=drive_file_id, fields="id", supportsAllDrives=True).execute(num_retries=5)
        return self._iter_chunks(svc, drive_file_id, chunk_size)

    @staticmethod
    def _iter_chunks(svc, drive_file_id: str, chunk_size: int) -> Iterator[bytes]:
        req = svc.files().get_media(fileId=drive_file_id, supportsAllDrives=True)
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, req, chunksize=chunk_size)
        done = False
        while not done:
            _, done = downloader.next_chunk(num_retries=5)
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate(0)

    def trash(self, drive_file_id: str) -> None:
        """Move to Drive trash (recoverable) rather than permanently deleting."""
        self._svc().files().update(
            fileId=drive_file_id, body={"trashed": True}, supportsAllDrives=True
        ).execute(num_retries=5)

    def list_files(self, folder_id: str) -> list[dict]:
        """List active non-trashed files directly under a folder ID."""
        try:
            svc = self._svc()
            q = f"'{folder_id}' in parents and trashed = false"
            res = svc.files().list(
                q=q, fields="files(id, name, mimeType, size, createdTime, modifiedTime)",
                supportsAllDrives=True, includeItemsFromAllDrives=True, pageSize=1000
            ).execute(num_retries=3)
            return res.get("files", [])
        except Exception as e:
            print(f"Notice listing Drive folder {folder_id}: {e}")
            return []


drive = DriveService()