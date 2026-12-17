import io
import json
import logging
import socket
import threading
from pathlib import Path
from typing import BinaryIO, Iterator

# Fast 10s socket timeout so slow/stalled Drive queries fail quickly and don't hang requests
socket.setdefaulttimeout(10)

from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload

from .config import settings

logger = logging.getLogger("fintax.drive")
SCOPES = ["https://www.googleapis.com/auth/drive"]
FOLDER_MIME = "application/vnd.google-apps.folder"
CATEGORIES = ["Payroll", "Accounting", "Correspondence", "Formation"]

CACHE_FILE = Path(__file__).resolve().parent.parent / "storage" / "drive_folder_cache.json"


class DriveService:
    def __init__(self) -> None:
        self._creds = self._build_creds()
        self._cache: dict[tuple[str, str], str] = {}  # (parent_id, name) -> folder_id
        self._path_cache: dict[str, str] = {}         # "part1/part2/..." -> folder_id
        self._lock = threading.Lock()
        self._upload_slots = threading.BoundedSemaphore(5)  # max 5 parallel uploads
        self._verified_folders: dict[str, float] = {}
        self.last_auth_error: str | None = None
        self._load_cache()

    def _load_cache(self) -> None:
        try:
            if CACHE_FILE.exists():
                data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
                for k, v in data.get("folders", {}).items():
                    if ":" in k:
                        parent_id, name = k.split(":", 1)
                        self._cache[(parent_id, name)] = v
                self._path_cache = data.get("paths", {})
        except Exception as e:
            logger.warning(f"Could not load drive folder cache: {e}")

    def _save_cache(self) -> None:
        try:
            CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
            serializable_folders = {f"{k[0]}:{k[1]}": v for k, v in self._cache.items()}
            payload = {
                "folders": serializable_folders,
                "paths": self._path_cache,
            }
            CACHE_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except Exception as e:
            logger.warning(f"Could not persist drive folder cache: {e}")

    @staticmethod
    def _build_creds():
        # OAuth user credentials take priority (files count against YOUR Drive storage)
        if settings.google_refresh_token:
            return Credentials(
                token=None,
                refresh_token=settings.google_refresh_token.strip(),
                token_uri="https://oauth2.googleapis.com/token",
                client_id=settings.google_client_id.strip() if settings.google_client_id else None,
                client_secret=settings.google_client_secret.strip() if settings.google_client_secret else None,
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
    def _is_folder_active(self, svc, folder_id: str) -> bool:
        import time

        now = time.monotonic()
        if now - self._verified_folders.get(folder_id, 0.0) < 30.0:
            return True
        try:
            meta = svc.files().get(
                fileId=folder_id,
                fields="id,trashed",
                supportsAllDrives=True,
            ).execute(num_retries=1)
            if meta.get("trashed"):
                return False
            self._verified_folders[folder_id] = now
            return True
        except Exception:
            return False

    def _get_or_create_folder(self, svc, name: str, parent_id: str) -> str:
        key = (parent_id, name)
        if key in self._cache:
            cached_id = self._cache[key]
            if self._is_folder_active(svc, cached_id):
                return cached_id
            self._cache.pop(key, None)
            self._verified_folders.pop(cached_id, None)

        safe = name.replace("\\", "\\\\").replace("'", "\\'")
        q = (
            f"name = '{safe}' and '{parent_id}' in parents "
            f"and mimeType = '{FOLDER_MIME}' and trashed = false"
        )
        res = svc.files().list(
            q=q, fields="files(id)", pageSize=1,
            supportsAllDrives=True, includeItemsFromAllDrives=True,
        ).execute(num_retries=2)
        files = res.get("files", [])

        if files:
            folder_id = files[0]["id"]
        else:
            folder_id = svc.files().create(
                body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
                fields="id", supportsAllDrives=True,
            ).execute(num_retries=2)["id"]

        self._cache[key] = folder_id
        return folder_id

    def _find_folder(self, svc, name: str, parent_id: str) -> str | None:
        safe = name.replace("\\", "\\\\").replace("'", "\\'")
        q = (
            f"name = '{safe}' and '{parent_id}' in parents "
            f"and mimeType = '{FOLDER_MIME}' and trashed = false"
        )
        response = svc.files().list(
            q=q,
            fields="files(id)",
            pageSize=2,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute(num_retries=2)
        folders = response.get("files", [])
        if len(folders) > 1:
            raise RuntimeError(f"Multiple Drive folders named {name!r} exist under the expected parent.")
        return folders[0]["id"] if folders else None

    def trash_client_folder(self, client_folder: str) -> bool:
        """Move an existing client's Drive folder and its contents to Drive Trash."""
        svc = self._svc()
        clientauth_id = self._find_folder(svc, "clientauth", settings.drive_root_folder_id)
        if clientauth_id is None:
            return False
        folder_id = self._find_folder(svc, client_folder, clientauth_id)
        if folder_id is None:
            return False

        item_ids = [folder_id]
        seen_ids = {folder_id}
        pending_folders = [folder_id]
        while pending_folders:
            parent_id = pending_folders.pop()
            page_token = None
            while True:
                response = svc.files().list(
                    q=f"'{parent_id}' in parents and trashed = false",
                    fields="nextPageToken,files(id,mimeType)",
                    pageSize=1000,
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                ).execute(num_retries=2)
                for item in response.get("files", []):
                    item_id = item["id"]
                    if item_id in seen_ids:
                        continue
                    seen_ids.add(item_id)
                    item_ids.append(item_id)
                    if item.get("mimeType") == FOLDER_MIME:
                        pending_folders.append(item_id)
                page_token = response.get("nextPageToken")
                if not page_token:
                    break

        for item_id in reversed(item_ids):
            svc.files().update(
                fileId=item_id,
                body={"trashed": True},
                supportsAllDrives=True,
            ).execute(num_retries=5)

        path_prefix = f"clientauth/{client_folder}"
        self._path_cache = {
            path: cached_id
            for path, cached_id in self._path_cache.items()
            if path != path_prefix and not path.startswith(f"{path_prefix}/")
        }
        self._cache = {
            key: cached_id
            for key, cached_id in self._cache.items()
            if cached_id not in seen_ids
        }
        for item_id in seen_ids:
            self._verified_folders.pop(item_id, None)
        self._save_cache()
        return True

    def ensure_path(self, parts: list[str]) -> str:
        """Create/find root/<parts...> and return an active (non-trashed) folder ID."""
        path_key = "/".join(parts)
        svc = self._svc()
        if path_key in self._path_cache:
            cached_path_id = self._path_cache[path_key]
            if self._is_folder_active(svc, cached_path_id):
                return cached_path_id
            self._path_cache.pop(path_key, None)
            self._verified_folders.pop(cached_path_id, None)

        with self._lock:  # prevents duplicate folders from concurrent uploads
            if path_key in self._path_cache:
                cached_path_id = self._path_cache[path_key]
                if self._is_folder_active(svc, cached_path_id):
                    return cached_path_id
                self._path_cache.pop(path_key, None)
                self._verified_folders.pop(cached_path_id, None)

            try:
                parent = settings.drive_root_folder_id
                for part in parts:
                    parent = self._get_or_create_folder(svc, part, parent)
                self.last_auth_error = None
            except Exception as exc:
                self.last_auth_error = str(exc)
                raise

            self._path_cache[path_key] = parent
            import time
            self._verified_folders[parent] = time.monotonic()
            self._save_cache()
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
            try:
                created = self._svc().files().create(
                    body={"name": filename, "parents": [folder_id]},
                    media_body=media, fields="id", supportsAllDrives=True,
                ).execute(num_retries=2)
                self.last_auth_error = None
                return created["id"]
            except Exception as exc:
                self.last_auth_error = str(exc)
                raise

    def check_connection(self) -> tuple[bool, str | None]:
        """Verify live Google Drive access without mutating folders."""
        try:
            self._svc().files().get(
                fileId=settings.drive_root_folder_id,
                fields="id,name",
                supportsAllDrives=True,
            ).execute(num_retries=1)
            self.last_auth_error = None
            return True, None
        except Exception as exc:
            self.last_auth_error = str(exc)
            return False, self.last_auth_error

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

    def is_file_active(self, drive_file_id: str) -> bool:
        """Return False only when Google Drive confirms the file is trashed or 404 Not Found."""
        from googleapiclient.errors import HttpError

        try:
            meta = self._svc().files().get(
                fileId=drive_file_id,
                fields="id,trashed",
                supportsAllDrives=True,
            ).execute(num_retries=1)
            self.last_auth_error = None
            return not bool(meta.get("trashed"))
        except HttpError as http_err:
            if getattr(http_err, "resp", None) is not None and http_err.resp.status == 404:
                return False
            return True
        except Exception as exc:
            self.last_auth_error = str(exc)
            return True

    def list_files(self, folder_id: str) -> list[dict]:
        """List active non-trashed files directly under a folder ID."""
        try:
            svc = self._svc()
            q = f"'{folder_id}' in parents and trashed = false"
            res = svc.files().list(
                q=q, fields="files(id, name, mimeType, size, createdTime, modifiedTime)",
                supportsAllDrives=True, includeItemsFromAllDrives=True, pageSize=1000
            ).execute(num_retries=2)
            self.last_auth_error = None
            return res.get("files", [])
        except Exception as e:
            self.last_auth_error = str(e)
            logger.warning("Listing Drive folder %s failed: %s", folder_id, e)
            return []

    def list_files_in_folders(self, folder_ids: set[str] | list[str]) -> dict[str, set[str]]:
        """Batch-list active non-trashed file IDs across multiple parent folders in minimal API calls."""
        unique_ids = [str(fid).strip() for fid in folder_ids if str(fid).strip()]
        result: dict[str, set[str]] = {fid: set() for fid in unique_ids}
        if not unique_ids:
            return result
        try:
            svc = self._svc()
            chunk_size = 20
            for idx in range(0, len(unique_ids), chunk_size):
                chunk = unique_ids[idx : idx + chunk_size]
                parent_clause = " or ".join(f"'{fid}' in parents" for fid in chunk)
                q = f"({parent_clause}) and trashed = false"
                page_token = None
                while True:
                    res = (
                        svc.files()
                        .list(
                            q=q,
                            fields="nextPageToken, files(id, parents)",
                            supportsAllDrives=True,
                            includeItemsFromAllDrives=True,
                            pageSize=1000,
                            pageToken=page_token,
                        )
                        .execute(num_retries=2)
                    )
                    for item in res.get("files", []):
                        file_id = item.get("id")
                        if not file_id:
                            continue
                        for parent_id in item.get("parents") or []:
                            if parent_id in result:
                                result[parent_id].add(str(file_id))
                    page_token = res.get("nextPageToken")
                    if not page_token:
                        break
            self.last_auth_error = None
            return result
        except Exception as e:
            self.last_auth_error = str(e)
            logger.warning("Batch listing Drive folders failed: %s", e)
            return {}


drive = DriveService()