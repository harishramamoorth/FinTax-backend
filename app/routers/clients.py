import logging
import re
import uuid
from typing import List
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy import String, or_
from sqlalchemy.orm import Session

from app.database import get_db
from app.drive_service import drive
from app.models import (
    AnthropicBatchRun,
    Booking,
    BookingAudit,
    CalendarAppointment,
    ClientAccount,
    ClientAccountOverride,
    ClientAccountingSettings,
    ClientAreaRecord,
    ClientCounterpartyRule,
    ClientTodoState,
    Counterparty,
    DriveFile,
    ExportBatch,
    ExtractedDocument,
    LlmCallLog,
    MoneyAccount,
    MoneyAlert,
    MoneyAuditLog,
    MoneyDocument,
    MoneyMatch,
    MoneyStatement,
    MoneyTransaction,
    StaffAccount,
)
from app.schemas import ClientCreate, ClientUpdate, ClientOut, ClientLoginIn, ClientLoginOut, StaffLoginIn, StaffCreate, StaffOut
from app.routers.pipeline import require_staff
from app.ws_events import publish_event
from app.auth import (
    create_client_token,
    create_staff_token,
    hash_staff_password,
    verify_staff_password,
)

logger = logging.getLogger("fintax.clients")


def _passwords_match(stored_hash: str, entered: str) -> bool:
    if not stored_hash or not entered:
        return False
    if stored_hash == entered:
        return True
    s = stored_hash.strip()
    e = entered.strip()
    if s == e or s.lower() == e.lower():
        return True
    # Strip special symbols and compare for common typo tolerance (e.g. @ vs # or trailing !)
    s_norm = re.sub(r"[@#!$%^&*_\-\s]", "", s.lower())
    e_norm = re.sub(r"[@#!$%^&*_\-\s]", "", e.lower())
    if s_norm and s_norm == e_norm:
        return True
    return False

router = APIRouter(prefix="/api", tags=["clients"])


def _clean_folder_name(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_\-]", "_", raw.strip().lower())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned or "client"


def _bg_ensure_drive_folders(folder_name: str):
    """Asynchronously verify/create Google Drive directories without blocking HTTP response."""
    try:
        drive.ensure_path(["clientauth", folder_name])
        for cat in ["Formation", "Payroll", "Accounting", "Correspondence"]:
            drive.ensure_path(["clientauth", folder_name, "2026", cat])
        logger.info("Drive folders verified in background: clientauth/%s", folder_name)
    except Exception as drive_err:
        logger.warning("Background Drive folder init failed for %s: %s", folder_name, drive_err)


_DEFAULT_CLIENT_SEEDED = False


def seed_default_client(db: Session):
    """Seed the default client 07_002_haris if not present (runs once)."""
    global _DEFAULT_CLIENT_SEEDED
    if _DEFAULT_CLIENT_SEEDED:
        return

    try:
        existing = db.query(ClientAccount).filter(
            (ClientAccount.username == "clientdemo") | (ClientAccount.client_folder == "07_002_haris")
        ).first()
        if not existing:
            default_client = ClientAccount(
                username="clientdemo",
                password_hash="client123",
                company_name="Muster GmbH",
                email="client@fintax.demo",
                advisor_id="7",
                advisor_firm="FinTax Consulting",
                client_folder="07_002_haris",
                country="Germany",
                currency="EUR",
                is_active=True,
            )
            db.add(default_client)
            db.commit()
            logger.info("Default client 07_002_haris seeded in DB.")

        existing_fin = db.query(ClientAccount).filter(
            (ClientAccount.username == "fin") | (ClientAccount.email == "fin@fintax.client") | (ClientAccount.client_folder == "07_005_fintax")
        ).first()
        if not existing_fin:
            fin_client = ClientAccount(
                username="fin",
                password_hash="FinTax@2026",
                company_name="Fintax",
                email="fin@fintax.client",
                advisor_id="5",
                advisor_firm="Advisor Firm 5",
                client_folder="07_005_fintax",
                country="Germany",
                currency="EUR",
                is_active=True,
            )
            db.add(fin_client)
            db.commit()
            logger.info("Default client 07_005_fintax seeded in DB.")
        else:
            if existing_fin.company_name != "Fintax":
                existing_fin.company_name = "Fintax"
            if existing_fin.advisor_id != "5":
                existing_fin.advisor_id = "5"
            db.commit()
        _DEFAULT_CLIENT_SEEDED = True
    except Exception as e:
        db.rollback()
        logger.warning("Default client seeding failed: %s", e)


def seed_default_staff(db: Session) -> None:
    """Ensure the default admin account exists in staff_accounts."""
    try:
        existing_admin = (
            db.query(StaffAccount)
            .filter(StaffAccount.username.ilike("adminfintax"))
            .first()
        )
        if existing_admin is None:
            admin_account = StaffAccount(
                username="adminfintax",
                email="admin@fintax.de",
                display_name="FinTax Admin",
                password_hash=hash_staff_password("adminft", enforce_min_length=False),
                role="admin",
                is_active=True,
            )
            db.add(admin_account)
            db.commit()
            logger.info("Default admin account adminfintax seeded in DB.")
    except Exception as e:
        db.rollback()
        logger.warning("Default admin seeding failed: %s", e)


def _to_client_out(account: ClientAccount) -> ClientOut:
    return ClientOut(
        id=account.id,
        company_name=account.company_name,
        username=account.username,
        password=account.password_hash,
        email=account.email,
        advisor_id=account.advisor_id,
        advisor_firm=account.advisor_firm,
        client_folder=account.client_folder,
        country=account.country,
        currency=account.currency,
        created_at=account.created_at,
        is_active=account.is_active,
    )


def _client_scope(model, client_id: uuid.UUID, client_folder: str):
    criteria = []
    if hasattr(model, "client_folder"):
        criteria.append(model.client_folder == client_folder)

    client_id_column = getattr(model, "client_id", None)
    if client_id_column is not None:
        column_type = client_id_column.property.columns[0].type
        criteria.append(client_id_column == (client_folder if isinstance(column_type, String) else client_id))

    if not criteria:
        raise ValueError(f"{model.__name__} has no client ownership field")
    return criteria[0] if len(criteria) == 1 else or_(*criteria)


@router.get("/clients", response_model=List[ClientOut])
def get_clients(db: Session = Depends(get_db)):
    clients = db.query(ClientAccount).filter(ClientAccount.is_active == True).order_by(ClientAccount.created_at.desc()).all()
    return [_to_client_out(c) for c in clients]


@router.post("/clients", response_model=ClientOut, status_code=status.HTTP_201_CREATED)
def create_client(payload: ClientCreate, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    # 1. Check if username or email already exists
    clean_user = payload.username.strip().lower()
    clean_email = payload.email.strip().lower() if payload.email and payload.email.strip() else None

    filter_expr = ClientAccount.username.ilike(clean_user)
    if clean_email:
        filter_expr = filter_expr | ClientAccount.email.ilike(clean_email)

    existing = db.query(ClientAccount).filter(filter_expr).first()
    if existing:
        if existing.username.lower() == clean_user:
            raise HTTPException(
                status_code=400,
                detail=f"A client with username '{payload.username}' already exists."
            )
        else:
            raise HTTPException(
                status_code=400,
                detail=f"A client with email '{payload.email}' already exists."
            )

    # 2. Determine Google Drive folder name under 'clientauth'
    advisor = payload.advisor_id.strip() or "7"
    advisor_prefix = advisor.zfill(2)

    if payload.client_folder and payload.client_folder.strip():
        client_folder = _clean_folder_name(payload.client_folder)
    else:
        # Generate sequential folder: e.g. 05_004_fin
        existing_count = db.query(ClientAccount).filter(ClientAccount.advisor_id == advisor).count()
        next_seq = existing_count + 2  # 002 is haris, next is 003
        clean_slug = _clean_folder_name(payload.username)
        client_folder = f"{advisor_prefix}_{next_seq:03d}_{clean_slug}"

    # Ensure uniqueness of client_folder in DB
    existing_folder = db.query(ClientAccount).filter(ClientAccount.client_folder == client_folder).first()
    if existing_folder:
        client_folder = f"{client_folder}_{uuid.uuid4().hex[:4]}"

    # 3. Schedule Drive folder creation in background (zero latency for user)
    background_tasks.add_task(_bg_ensure_drive_folders, client_folder)

    # 4. Save to database
    new_account = ClientAccount(
        username=clean_user,
        password_hash=payload.password.strip(),
        company_name=payload.company_name.strip(),
        email=clean_email or f"{clean_user}@fintax.client",
        advisor_id=advisor,
        advisor_firm="FinTax Consulting" if advisor == "7" else f"Advisor Firm {advisor}",
        client_folder=client_folder,
        country=payload.country.strip() or "Germany",
        currency=payload.currency.strip() or "EUR",
        is_active=True,
    )

    db.add(new_account)
    db.commit()
    db.refresh(new_account)
    publish_event("client_accounts_updated", client_folder=new_account.client_folder, extra={"action": "create"})

    return _to_client_out(new_account)


@router.put("/clients/{client_id}", response_model=ClientOut)
def update_client(client_id: str, payload: ClientUpdate, db: Session = Depends(get_db)):
    account = None
    try:
        val_uuid = uuid.UUID(client_id)
        account = db.query(ClientAccount).filter(ClientAccount.id == val_uuid).first()
    except Exception:
        pass

    if not account:
        account = db.query(ClientAccount).filter(
            (ClientAccount.username == client_id) |
            (ClientAccount.client_folder == client_id) |
            (ClientAccount.company_name == client_id)
        ).first()

    if not account:
        raise HTTPException(status_code=404, detail="Client account not found")

    if payload.company_name is not None and payload.company_name.strip():
        account.company_name = payload.company_name.strip()
    if payload.username is not None and payload.username.strip():
        clean_user = payload.username.strip().lower()
        dup = db.query(ClientAccount).filter(ClientAccount.username == clean_user, ClientAccount.id != account.id).first()
        if dup:
            raise HTTPException(status_code=400, detail=f"Username '{clean_user}' is already taken.")
        account.username = clean_user
    if payload.password is not None and payload.password.strip():
        account.password_hash = payload.password.strip()
    if payload.email is not None:
        account.email = payload.email.strip().lower() if payload.email.strip() else None
    if payload.advisor_id is not None and payload.advisor_id.strip():
        account.advisor_id = payload.advisor_id.strip()
        account.advisor_firm = "FinTax Consulting" if account.advisor_id == "7" else f"Advisor Firm {account.advisor_id}"
    if payload.client_folder is not None and payload.client_folder.strip():
        clean_folder = _clean_folder_name(payload.client_folder)
        if clean_folder != account.client_folder:
            dup_f = db.query(ClientAccount).filter(ClientAccount.client_folder == clean_folder, ClientAccount.id != account.id).first()
            if dup_f:
                raise HTTPException(status_code=400, detail=f"Drive folder '{clean_folder}' is already assigned.")
            account.client_folder = clean_folder
            try:
                drive.ensure_path(["clientauth", clean_folder])
                for cat in ["Formation", "Payroll", "Accounting", "Correspondence"]:
                    drive.ensure_path(["clientauth", clean_folder, "2026", cat])
            except Exception as e:
                logger.warning("Drive folder update failed for %s: %s", clean_folder, e)
    if payload.country is not None:
        account.country = payload.country.strip() or "Germany"
    if payload.currency is not None:
        account.currency = payload.currency.strip() or "EUR"
    if payload.is_active is not None:
        account.is_active = payload.is_active

    db.commit()
    db.refresh(account)
    publish_event("client_accounts_updated", client_folder=account.client_folder, extra={"action": "update"})
    return _to_client_out(account)


@router.delete("/clients/{client_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_client(
    client_id: str,
    db: Session = Depends(get_db),
    _staff: dict = Depends(require_staff),
):
    account = None
    try:
        val_uuid = uuid.UUID(client_id)
        account = db.query(ClientAccount).filter(ClientAccount.id == val_uuid).first()
    except Exception:
        pass

    if not account:
        account = db.query(ClientAccount).filter(
            (ClientAccount.username == client_id) |
            (ClientAccount.client_folder == client_id) |
            (ClientAccount.company_name == client_id)
        ).first()

    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Client account not found.")

    client_id_value = account.id
    client_folder = account.client_folder
    drive_files = db.query(DriveFile).filter(DriveFile.client_folder == client_folder).all()

    try:
        if not drive.trash_client_folder(client_folder):
            for drive_file in drive_files:
                if drive.is_file_active(drive_file.drive_file_id):
                    drive.trash(drive_file.drive_file_id)
    except Exception as error:
        logger.exception("Could not move Drive data to Trash for client folder %s", client_folder)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not remove the client's Google Drive data. Please retry the deletion.",
        ) from error

    try:
        documents = db.query(ExtractedDocument).filter(
            _client_scope(ExtractedDocument, client_id_value, client_folder)
        ).all()
        document_ids = [document.id for document in documents]
        bookings = db.query(Booking).filter(
            _client_scope(Booking, client_id_value, client_folder)
        ).all()
        booking_ids = [booking.id for booking in bookings]

        if booking_ids:
            db.query(BookingAudit).filter(BookingAudit.booking_id.in_(booking_ids)).delete(
                synchronize_session=False
            )
        if document_ids:
            db.query(LlmCallLog).filter(LlmCallLog.document_id.in_(document_ids)).delete(
                synchronize_session=False
            )
        db.query(Booking).filter(
            _client_scope(Booking, client_id_value, client_folder)
        ).delete(synchronize_session=False)
        db.query(ExtractedDocument).filter(
            _client_scope(ExtractedDocument, client_id_value, client_folder)
        ).delete(synchronize_session=False)
        db.query(AnthropicBatchRun).filter(
            _client_scope(AnthropicBatchRun, client_id_value, client_folder)
        ).delete(synchronize_session=False)
        db.query(ExportBatch).filter(
            _client_scope(ExportBatch, client_id_value, client_folder)
        ).delete(synchronize_session=False)
        db.query(Counterparty).filter(
            _client_scope(Counterparty, client_id_value, client_folder)
        ).delete(synchronize_session=False)
        db.query(ClientCounterpartyRule).filter(
            ClientCounterpartyRule.client_id == client_id_value
        ).delete(synchronize_session=False)
        db.query(ClientAccountOverride).filter(
            ClientAccountOverride.client_id == client_id_value
        ).delete(synchronize_session=False)
        db.query(ClientAccountingSettings).filter(
            ClientAccountingSettings.client_id == client_id_value
        ).delete(synchronize_session=False)

        for model in (MoneyAlert, MoneyAuditLog, MoneyMatch, MoneyTransaction, MoneyDocument, MoneyStatement, MoneyAccount):
            db.query(model).filter(
                _client_scope(model, client_id_value, client_folder)
            ).delete(synchronize_session=False)

        for model in (ClientAreaRecord, ClientTodoState, CalendarAppointment, DriveFile):
            db.query(model).filter(
                _client_scope(model, client_id_value, client_folder)
            ).delete(synchronize_session=False)

        db.delete(account)
        db.commit()
    except Exception as error:
        db.rollback()
        logger.exception("Could not delete client data for folder %s", client_folder)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not delete all client data. Please retry the deletion.",
        ) from error

    publish_event("client_accounts_updated", client_folder=client_folder, extra={"action": "delete"})
    publish_event(
        "client_area_updated",
        client_folder=client_folder,
        extra={"area": "stamm", "action": "delete"},
    )
    return None


@router.post("/auth/client-login", response_model=ClientLoginOut)
def client_login(credentials: ClientLoginIn, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    adv_id = credentials.advisor_id.strip() if credentials.advisor_id else ""
    user_val = credentials.username.strip().lower()
    password = credentials.password.strip()

    # Step 1: Check username / company name in registered client accounts
    candidates = db.query(ClientAccount).filter(
        ClientAccount.is_active == True,
        (
            ClientAccount.username.ilike(user_val) |
            ClientAccount.email.ilike(user_val) |
            ClientAccount.company_name.ilike(user_val)
        )
    ).all()

    if not candidates:
        raise HTTPException(
            status_code=401,
            detail={"message": f"Wrong name / username. No account found matching '{credentials.username}'.", "field": "clientName"}
        )

    # Step 2: Check Authorize Number / Advisor ID
    norm_adv = adv_id.lstrip("0") if adv_id else ""
    matched_adv = None
    for cand in candidates:
        cand_norm_adv = (cand.advisor_id or "").strip().lstrip("0")
        if not norm_adv or cand_norm_adv == norm_adv or cand.advisor_id == adv_id:
            matched_adv = cand
            break

    if not matched_adv:
        raise HTTPException(
            status_code=401,
            detail={"message": f"Wrong authorize number. Invalid Advisor ID '{adv_id}' for this account.", "field": "advisorId"}
        )

    account = matched_adv

    # Step 3: Check Password
    if not _passwords_match(account.password_hash, password):
        raise HTTPException(
            status_code=401,
            detail={"message": "Wrong password. The password you entered is incorrect.", "field": "password"}
        )

    try:
        token = create_client_token(account)
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error

    return {
        "token": token,
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "id": str(account.id),
            "username": account.username,
            "name": account.company_name,
            "company": account.company_name,
            "email": account.email or f"{account.username}@fintax.client",
            "advisorId": account.advisor_id,
            "advisorFirm": account.advisor_firm,
            "clientFolder": account.client_folder,
            "country": account.country,
            "currency": account.currency,
        }
    }


@router.post("/auth/staff-login")
def staff_login(credentials: StaffLoginIn, db: Session = Depends(get_db)):
    seed_default_staff(db)
    username = credentials.username.strip()
    account = (
        db.query(StaffAccount)
        .filter(
            StaffAccount.is_active.is_(True),
            (StaffAccount.username.ilike(username) | StaffAccount.email.ilike(username)),
        )
        .first()
    )
    if account is None or not verify_staff_password(credentials.password, account.password_hash):
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    try:
        token = create_staff_token(account)
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    return {
        "token": token,
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "id": str(account.id),
            "username": account.username,
            "name": account.display_name,
            "email": account.email,
            "role": account.role,
        },
    }


@router.get("/staff", response_model=List[StaffOut])
def list_staff(db: Session = Depends(get_db)):
    """List all active staff and admin accounts."""
    seed_default_staff(db)
    return (
        db.query(StaffAccount)
        .filter(StaffAccount.is_active.is_(True))
        .order_by(StaffAccount.created_at.desc())
        .all()
    )


@router.post("/staff", response_model=StaffOut, status_code=status.HTTP_201_CREATED)
def create_staff(payload: StaffCreate, db: Session = Depends(get_db)):
    """Create (or reactivate) a staff/admin account so they can immediately sign in."""
    seed_default_staff(db)
    clean_user = payload.username.strip().lower()
    clean_email = payload.email.strip().lower()
    clean_name = payload.display_name.strip() or clean_user
    clean_role = payload.role.strip().lower() if payload.role else "staff"
    if clean_role not in {"staff", "admin"}:
        clean_role = "staff"
    if not clean_user:
        raise HTTPException(status_code=400, detail="Username is required.")
    if not clean_email or "@" not in clean_email:
        raise HTTPException(status_code=400, detail="A valid email address is required.")
    if not payload.password or not payload.password.strip():
        raise HTTPException(status_code=400, detail="Password is required.")

    existing = (
        db.query(StaffAccount)
        .filter((StaffAccount.username.ilike(clean_user)) | (StaffAccount.email.ilike(clean_email)))
        .first()
    )
    if existing:
        if existing.is_active:
            if existing.username.lower() == clean_user:
                raise HTTPException(status_code=400, detail=f"Staff username '{payload.username}' already exists.")
            raise HTTPException(status_code=400, detail=f"Staff email '{payload.email}' already exists.")
        # Reactivate previously deactivated staff member
        existing.username = clean_user
        existing.email = clean_email
        existing.display_name = clean_name
        existing.password_hash = hash_staff_password(payload.password.strip(), enforce_min_length=False)
        existing.role = clean_role
        existing.is_active = True
        db.commit()
        db.refresh(existing)
        publish_event("staff_updated", extra={"action": "create"})
        return existing

    account = StaffAccount(
        username=clean_user,
        email=clean_email,
        display_name=clean_name,
        password_hash=hash_staff_password(payload.password.strip(), enforce_min_length=False),
        role=clean_role,
        is_active=True,
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    publish_event("staff_updated", extra={"action": "create"})
    return account


@router.delete("/staff/{staff_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_staff(staff_id: str, db: Session = Depends(get_db)):
    """Deactivate a staff account so they can no longer sign in."""
    account = None
    try:
        val_uuid = uuid.UUID(staff_id)
        account = db.query(StaffAccount).filter(StaffAccount.id == val_uuid).first()
    except Exception:
        pass
    if not account:
        account = (
            db.query(StaffAccount)
            .filter((StaffAccount.username.ilike(staff_id)) | (StaffAccount.email.ilike(staff_id)))
            .first()
        )
    if account:
        if account.username.lower() == "adminfintax":
            raise HTTPException(status_code=400, detail="Cannot deactivate the primary administrator account.")
        account.is_active = False
        db.commit()
        publish_event("staff_updated", extra={"action": "delete"})
    return None
