from getpass import getpass

from app.auth import hash_staff_password
from app.database import SessionLocal, ensure_tables
from app.models import StaffAccount


def main() -> None:
    ensure_tables()
    username = input("Username: ").strip()
    email = input("Work email: ").strip().lower()
    display_name = input("Display name: ").strip()
    role = input("Role (staff/admin): ").strip().lower()
    if not username or not email or not display_name:
        raise SystemExit("Username, work email, and display name are required.")
    if role not in {"staff", "admin"}:
        raise SystemExit("Role must be staff or admin.")

    password = getpass("Password (minimum 14 characters): ")
    confirmation = getpass("Confirm password: ")
    if password != confirmation:
        raise SystemExit("Passwords do not match.")

    try:
        password_hash = hash_staff_password(password)
    except ValueError as error:
        raise SystemExit(str(error)) from error

    with SessionLocal() as db:
        duplicate = (
            db.query(StaffAccount)
            .filter(
                (StaffAccount.username.ilike(username))
                | (StaffAccount.email.ilike(email))
            )
            .first()
        )
        if duplicate:
            raise SystemExit("A staff account with that username or email already exists.")
        db.add(
            StaffAccount(
                username=username,
                email=email,
                display_name=display_name,
                password_hash=password_hash,
                role=role,
            )
        )
        db.commit()
    print(f"Created {role} account for {username}.")


if __name__ == "__main__":
    main()
