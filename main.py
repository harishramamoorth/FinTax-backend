from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.database import Base, engine
from app import api 

app = FastAPI(title="Drive Document API")

# Restrict origins to your real frontend URL(s) in production
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Quick start only - use Alembic migrations for real environments
Base.metadata.create_all(bind=engine)

app.include_router(api.router)