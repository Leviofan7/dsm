"""P6.3-UX HTTP API: видимая раскадровка, предложения и кнопки согласия."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

import models
from auth import require_admin
from database import get_db
from services import storyboard as sb
from services import storyboard_ux as ux

router = APIRouter(prefix="/storyboard", tags=["storyboard-ux"])


def _http_error(exc: sb.StoryboardError) -> HTTPException:
    status = 409
    if exc.code in ("CONVERSATION_NOT_FOUND", "PROPOSAL_NOT_FOUND", "PROJECT_NOT_FOUND"):
        status = 404
    elif exc.code in ("PROPOSAL_FORBIDDEN", "PROPOSAL_CONVERSATION_MISMATCH"):
        status = 403
    return HTTPException(status_code=status, detail=exc.as_dict())


@router.get("/conversations/{conversation_id}")
def get_conversation_storyboard(
    conversation_id: str,
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        return ux.conversation_state(conversation_id, current_user.id, session=db)
    except sb.StoryboardError as exc:
        raise _http_error(exc) from exc


@router.post("/proposals/{proposal_id}/decide")
async def decide_proposal(
    proposal_id: str,
    request: Request,
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    body = await request.json()
    event_id = str(body.get("event_id") or "").strip() or str(uuid.uuid4())
    conversation_id = body.get("conversation_id")
    try:
        return ux.accept_proposal(
            proposal_id,
            conversation_id=str(conversation_id) if conversation_id else None,
            user_id=current_user.id,
            event_id=event_id,
            source="button",
            text=body.get("text"),
            session=db,
        )
    except sb.StoryboardError as exc:
        raise _http_error(exc) from exc
