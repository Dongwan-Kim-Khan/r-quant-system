"""
AL-SANGMOO QUANT TERMINAL: AUTOPILOT APIRouter
REST endpoints for inspecting and controlling the 100% Full-Auto Pilot Quant Trader.
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from al_sangmoo.core.auth import require_mutating_auth
from al_sangmoo.domain.risk.autopilot_trader import default_autopilot

router = APIRouter(prefix="/api/autopilot", tags=["AutoPilot"])


class AutoPilotToggleRequest(BaseModel):
    enabled: bool = Field(..., description="True to enable full-auto buying, False to pause")


@router.get("/status")
async def get_autopilot_status():
    """Returns the operational status, current schedule, and recent autonomous trades."""
    return default_autopilot.get_status()


@router.post("/toggle", dependencies=[Depends(require_mutating_auth)])
async def toggle_autopilot(req: AutoPilotToggleRequest):
    """Enables or pauses the full-auto buying engine (remembered across server restarts)."""
    default_autopilot.set_enabled_by_operator(req.enabled)
    return {
        "status": "success",
        "is_enabled": default_autopilot.is_enabled,
        "message": f"전자동 매수(Auto-Buy) 기능이 {'활성화(ON)' if req.enabled else '비활성화(PAUSED)'}되었습니다."
    }


@router.post("/trigger_now", dependencies=[Depends(require_mutating_auth)])
async def trigger_autopilot_now():
    """
    Request today's guarded entry cycle.

    This endpoint does not bypass the previous-EOD/next-open schedule and does
    not rebuild a partial intraday daily-bar scan.
    """
    res = await default_autopilot.run_autopilot_cycle(
        force_scan=False,
        enforce_entry_schedule=True,
    )
    return res