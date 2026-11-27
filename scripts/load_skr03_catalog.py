from app.database import SessionLocal, ensure_tables
from app.services.accounting.pipeline import load_skr03_catalog


def main() -> None:
    ensure_tables()
    with SessionLocal() as db:
        count = load_skr03_catalog(db)
    print(f"Loaded {count} SKR03 accounts.")


if __name__ == "__main__":
    main()
