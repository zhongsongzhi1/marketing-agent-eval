from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db


router = APIRouter()


@router.get("/health")
async def health_check():

    return {
        "status": "ok",
        "message": "Marketing Agent Evaluation is running",
    }


@router.get("/health/db")
async def database_health_check(db: AsyncSession = Depends(get_db)):

    await db.execute(text("SELECT 1"))

    return {
        "status": "ok",
        "database": "connected",
    }
