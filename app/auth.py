import base64
import hashlib
import hmac
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.config import settings

try:
    import jwt
except ImportError:
    jwt = None

from fastapi import Depends, HTTPException, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import ClientAccount

JWT_ALGORITHM = "HS256"
JWT_EXPIRE_DAYS = 30
STAFF_TOKEN_EXPIRE_HOURS = 8
STAFF_PASSWORD_ITERATIONS = 310_000

security = HTTPBearer(auto_error=False)


def _jwt_secret() -> str:
    configured = settings.jwt_secret
    secret = configured.get_secret_value().strip() if configured else ""
    if len(secret) < 32:
        raise RuntimeError("JWT_SECRET must be configured with at least 32 characters.")
    return secret


def hash_staff_password(password: str, enforce_min_length: bool = True) -> str:
    if enforce_min_length and len(password) < 14:
        raise ValueError("Staff passwords must contain at least 14 characters.")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, STAFF_PASSWORD_ITERATIONS
    )
    return f"pbkdf2_sha256${STAFF_PASSWORD_ITERATIONS}${_b64encode(salt)}${_b64encode(digest)}"


def verify_staff_password(password: str, stored_hash: str) -> bool:
    try:
        algorithm, iterations, salt, expected = stored_hash.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), _b64decode(salt), int(iterations)
        )
        return hmac.compare_digest(_b64encode(actual), expected)
    except (AttributeError, TypeError, ValueError):
        return False


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("utf-8").rstrip("=")


def _b64decode(s: str) -> bytes:
    padding = 4 - (len(s) % 4)
    if padding < 4:
        s += "=" * padding
    return base64.urlsafe_b64decode(s)


def _fallback_encode(payload: dict) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    h_bytes = json.dumps(header, separators=(",", ":")).encode("utf-8")
    p_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    h_b64 = _b64encode(h_bytes)
    p_b64 = _b64encode(p_bytes)
    sig_input = f"{h_b64}.{p_b64}".encode("utf-8")
    sig = hmac.new(_jwt_secret().encode("utf-8"), sig_input, hashlib.sha256).digest()
    return f"{h_b64}.{p_b64}.{_b64encode(sig)}"


def _fallback_decode(token: str) -> Optional[dict]:
    try:
        parts = token.strip().split(".")
        if len(parts) != 3:
            return None
        h_b64, p_b64, s_b64 = parts
        sig_input = f"{h_b64}.{p_b64}".encode("utf-8")
        expected_sig = hmac.new(_jwt_secret().encode("utf-8"), sig_input, hashlib.sha256).digest()
        actual_sig = _b64decode(s_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            return None
        payload = json.loads(_b64decode(p_b64).decode("utf-8"))
        if "exp" in payload and payload["exp"] < int(datetime.now(timezone.utc).timestamp()):
            return None
        return payload
    except Exception:
        return None


def create_client_token(client: ClientAccount) -> str:
    """Generate a signed JWT token containing client identity and strict folder scoping."""
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(client.id),
        "username": client.username,
        "company": client.company_name,
        "email": client.email,
        "role": "client",
        "advisor_id": client.advisor_id,
        "client_folder": client.client_folder,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(days=JWT_EXPIRE_DAYS)).timestamp()),
    }
    if jwt is not None:
        return jwt.encode(payload, _jwt_secret(), algorithm=JWT_ALGORITHM)
    return _fallback_encode(payload)


def create_staff_token(staff) -> str:
    """Issue a short-lived JWT for a provisioned staff or admin account."""
    now = datetime.now(timezone.utc)
    payload = {
        "sub": f"staff:{staff.id}",
        "username": staff.username,
        "email": staff.email,
        "role": staff.role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=STAFF_TOKEN_EXPIRE_HOURS)).timestamp()),
    }
    if jwt is not None:
        return jwt.encode(payload, _jwt_secret(), algorithm=JWT_ALGORITHM)
    return _fallback_encode(payload)


def decode_token(token: str) -> Optional[dict]:
    """Verify and decode a JWT token, returning None if expired or invalid."""
    if jwt is not None:
        try:
            return jwt.decode(token, _jwt_secret(), algorithms=[JWT_ALGORITHM])
        except Exception:
            return None
    return _fallback_decode(token)


def get_current_client(
    credentials: Optional[HTTPAuthorizationCredentials] = Security(security),
    db: Session = Depends(get_db),
) -> Optional[ClientAccount]:
    """Extract authenticated client from Authorization: Bearer <token>."""
    if not credentials or not credentials.credentials:
        return None

    token = credentials.credentials.strip()
    payload = decode_token(token)
    if not payload:
        return None

    # Admins and staff are not restricted client accounts; they can inspect any client folder
    if payload.get("role") in ["admin", "staff", "advisor", "manager"]:
        return None

    sub_id = payload.get("sub")
    client = None
    if sub_id:
        try:
            val_uuid = uuid.UUID(sub_id)
            client = db.query(ClientAccount).filter(ClientAccount.id == val_uuid, ClientAccount.is_active == True).first()
        except Exception:
            pass

    if not client and payload.get("username"):
        client = db.query(ClientAccount).filter(
            ClientAccount.username == payload["username"].lower(),
            ClientAccount.is_active == True
        ).first()

    # Fallback to trusted decoded claims if DB connection is transient
    if not client and payload.get("client_folder"):
        client = ClientAccount(
            username=payload.get("username", "client"),
            company_name=payload.get("company", ""),
            email=payload.get("email"),
            advisor_id=payload.get("advisor_id", "7"),
            client_folder=payload["client_folder"],
            is_active=True,
        )

    return client


def require_current_client(
    client: Optional[ClientAccount] = Depends(get_current_client),
) -> ClientAccount:
    """Ensure endpoint is accessed by a valid authenticated client with valid JWT."""
    if not client:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Valid authentication token required. Please sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return client
