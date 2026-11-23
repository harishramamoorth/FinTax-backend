from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session

from app.database import Base, engine, get_db
from app import api
from app.routers import accounting, clients

app = FastAPI(title="Drive Document API")

# CORS configuration supporting localhost, 127.0.0.1 on any port with credentials
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:3001",
        "http://127.0.0.1:3001",
    ],
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Quick start only - use Alembic migrations for real environments
try:
    from sqlalchemy import text
    Base.metadata.create_all(bind=engine)
    if "postgresql" in str(engine.url):
        with engine.connect() as conn:
            conn.execute(text("ALTER TABLE drive_files ADD COLUMN IF NOT EXISTS warning VARCHAR(500);"))
            conn.execute(text("ALTER TABLE drive_files ADD COLUMN IF NOT EXISTS document_type VARCHAR(100);"))
            conn.commit()
except Exception as e:
    print(f"Note: Database initialization deferred ({e})")

app.include_router(api.router)
app.include_router(accounting.router)
app.include_router(clients.router)

# Support direct delete endpoint /files/{file_id} without /api prefix
@app.delete("/files/{file_id}", status_code=204)
def delete_file_no_prefix(file_id: str, db: Session = Depends(get_db)):
    return api.delete_file(file_id=file_id, db=db)
