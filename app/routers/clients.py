import re
import uuid
from typing import List
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.drive_service import drive
from app.models import ClientAccount
from app.schemas import ClientCreate, ClientOut, ClientLoginIn, ClientLoginOut

router = APIRouter(prefix="/api", tags=["clients"])


def _clean_folder_name(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_\-]", "_", raw.strip().lower())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned or "client"


def seed_default_client(db: Session):
    """Seed the default client 07_002_haris if not present."""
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
        try:
            db.commit()
            print("✅ Default client 07_002_haris seeded in DB.")
        except Exception as e:
            db.rollback()
            print(f"Notice during seeding: {e}")


@router.get("/clients", response_model=List[ClientOut])
def get_clients(db: Session = Depends(get_db)):
    seed_default_client(db)
    clients = db.query(ClientAccount).filter(ClientAccount.is_active == True).order_by(ClientAccount.created_at.desc()).all()
    return clients


@router.post("/clients", response_model=ClientOut, status_code=status.HTTP_201_CREATED)
def create_client(payload: ClientCreate, db: Session = Depends(get_db)):
    seed_default_client(db)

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
        # Generate sequential folder: e.g. 07_003_acme
        existing_count = db.query(ClientAccount).filter(ClientAccount.advisor_id == advisor).count()
        next_seq = existing_count + 2  # 002 is haris, next is 003
        clean_slug = _clean_folder_name(payload.username)
        client_folder = f"{advisor_prefix}_{next_seq:03d}_{clean_slug}"

    # Ensure uniqueness of client_folder in DB
    existing_folder = db.query(ClientAccount).filter(ClientAccount.client_folder == client_folder).first()
    if existing_folder:
        client_folder = f"{client_folder}_{uuid.uuid4().hex[:4]}"

    # 3. Create Google Drive folder in reality under clientauth
    try:
        # A. Ensure folder 'clientauth/<client_folder>' exists
        drive.ensure_path(["clientauth", client_folder])
        # B. Pre-create 2026 category folders: Formation, Payroll, Accounting, Correspondence
        for cat in ["Formation", "Payroll", "Accounting", "Correspondence"]:
            drive.ensure_path(["clientauth", client_folder, "2026", cat])
        print(f"✅ Google Drive folder created: clientauth/{client_folder} (with 2026 functional areas)")
    except Exception as drive_err:
        print(f"⚠️ Warning: Could not create Drive folder synchronously: {drive_err}")
        # We proceed so the client is not blocked if Drive is temporarily unreachable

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

    return new_account


@router.post("/auth/client-login", response_model=ClientLoginOut)
def client_login(credentials: ClientLoginIn, db: Session = Depends(get_db)):
    seed_default_client(db)

    adv_id = credentials.advisor_id.strip()
    user_val = credentials.username.strip().lower()
    password = credentials.password.strip()

    # Find client by advisor_id + (username or email or company)
    account = db.query(ClientAccount).filter(
        ClientAccount.advisor_id == adv_id,
        ClientAccount.is_active == True,
        (ClientAccount.username.ilike(user_val) | ClientAccount.email.ilike(user_val) | ClientAccount.company_name.ilike(user_val))
    ).first()

    if not account or account.password_hash != password:
        raise HTTPException(
            status_code=401,
            detail="Invalid Advisor ID, username, or password. Please verify your login details."
        )

    return {
        "token": f"fintax-session-{account.id}",
        "user": {
            "id": str(account.id),
            "username": account.username,
            "name": account.company_name,
            "company": account.company_name,
            "email": account.email,
            "advisorId": account.advisor_id,
            "advisorFirm": account.advisor_firm,
            "clientFolder": account.client_folder,
            "country": account.country,
            "currency": account.currency,
        }
    }


@router.delete("/clients/{client_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_client(client_id: uuid.UUID, db: Session = Depends(get_db)):
    account = db.get(ClientAccount, client_id)
    if not account:
        raise HTTPException(status_code=404, detail="Client not found")
    account.is_active = False
    db.commit()
    return None
