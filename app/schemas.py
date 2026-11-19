from datetime import datetime
from enum import Enum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, computed_field


class Category(str, Enum):
    payroll = "Payroll"
    accounting = "Accounting"
    correspondence = "Correspondence"
    formation = "Formation"


class FileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    client_folder: str
    category: str
    year: int
    month: int | None
    is_csv: bool
    filename: str
    mime_type: str
    size_bytes: int
    uploaded_by: str | None
    uploaded_at: datetime

    @computed_field
    @property
    def content_url(self) -> str:
        return f"/api/files/{self.id}/content"


class FileList(BaseModel):
    total: int
    page: int
    page_size: int
    items: list[FileOut]


class InitYearIn(BaseModel):
    client_folder: str
    year: int


class InitYearOut(BaseModel):
    client_folder: str
    year: int
    folders_ready: int