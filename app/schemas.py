from datetime import datetime
from enum import Enum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, computed_field


class Category(str, Enum):
    payroll = "Payroll"
    accounting = "Accounting"
    correspondence = "Correspondence"
    formation = "Formation"

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            val_lower = value.strip().lower()
            if val_lower in {"formation", "company documents", "company_documents", "company"}:
                return cls.formation
            if val_lower in {"payroll", "lohn"}:
                return cls.payroll
            if val_lower in {"accounting", "buchhaltung"}:
                return cls.accounting
            if val_lower in {"correspondence", "korrespondenz", "letters"}:
                return cls.correspondence
        return None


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
    is_deleted: bool = False
    deleted_by_role: str | None = None
    deleted_by: str | None = None
    deleted_at: datetime | None = None
    warning: str | None = None
    document_type: str | None = None
    pipeline_status: str | None = None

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


class ClientCreate(BaseModel):
    company_name: str
    username: str
    password: str
    email: str | None = None
    advisor_id: str = "7"
    client_folder: str | None = None
    country: str = "Germany"
    currency: str = "EUR"


class ClientUpdate(BaseModel):
    company_name: str | None = None
    username: str | None = None
    password: str | None = None
    email: str | None = None
    advisor_id: str | None = None
    client_folder: str | None = None
    country: str | None = None
    currency: str | None = None
    is_active: bool | None = None


class ClientOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    company_name: str
    username: str
    password: str | None = None
    email: str | None = None
    advisor_id: str
    advisor_firm: str
    client_folder: str
    country: str
    currency: str
    created_at: datetime
    is_active: bool


class ClientLoginIn(BaseModel):
    advisor_id: str
    username: str
    password: str


class ClientLoginOut(BaseModel):
    token: str
    access_token: str | None = None
    token_type: str = "bearer"
    user: dict


class StaffLoginIn(BaseModel):
    username: str
    password: str


class StaffCreate(BaseModel):
    username: str
    email: str
    display_name: str
    password: str
    role: str = "staff"


class StaffOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    username: str
    email: str
    display_name: str
    role: str
    is_active: bool
    created_at: datetime