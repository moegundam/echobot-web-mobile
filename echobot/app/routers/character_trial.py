from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from ..services.character_trial import CharacterTrialDenied, CharacterTrialService
from ..state import require_admin_user

router = APIRouter(prefix="/admin", tags=["character-trial"])
_service = CharacterTrialService()


class CharacterTrialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    prompt: str = Field(min_length=1, max_length=4096)
    message: str = Field(min_length=1, max_length=8192)
    model: str = Field(min_length=1, max_length=200)


class CharacterTrialResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reply: str
    model: str


@router.post("/character-trial", response_model=CharacterTrialResponse)
async def character_trial(
    payload: CharacterTrialRequest,
    response: Response,
    _admin: str = Depends(require_admin_user),
) -> CharacterTrialResponse:
    """Run one explicit stateless turn.  No history, tools, or fallback are supplied."""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        result = await _service.run(
            prompt=payload.prompt,
            message=payload.message,
            model=payload.model,
        )
    except CharacterTrialDenied as exc:
        raise HTTPException(status_code=403, detail="Character trial is unavailable") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail="Character trial failed") from exc
    return CharacterTrialResponse(**result)


__all__ = ["router"]
