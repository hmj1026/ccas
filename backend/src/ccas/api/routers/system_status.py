"""需登入的運作狀態。"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.api.schemas import ApiResponse
from ccas.config import Settings, get_settings
from ccas.services.gmail_health import build_gmail_auth_summary
from ccas.services.schemas import GmailAuthSummary
from ccas.storage.database import get_db_session

router = APIRouter(prefix="/api/system", tags=["system"])


class SystemStatus(BaseModel):
    gmail: GmailAuthSummary


@router.get("/status", response_model=ApiResponse[SystemStatus])
async def get_system_status(
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[SystemStatus]:
    """需登入的運作狀態；只讀本機狀態，不呼叫 Google。"""
    return ApiResponse(
        data=SystemStatus(gmail=await build_gmail_auth_summary(session, settings))
    )
