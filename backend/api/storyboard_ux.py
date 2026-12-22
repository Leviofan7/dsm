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
from services import storyboard_variants as variants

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


@router.post("/projects/{project_id}/variants")
async def create_project_variants(
    project_id: str,
    request: Request,
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """P6.5: один цикл — 3 варианта, control-кадры, критик по изображениям."""
    body = await request.json()
    try:
        return await variants.create_variant_set(
            project_id,
            task_id=body.get("task_id"),
            conversation_id=body.get("conversation_id"),
            brief=body.get("brief"),
            variants_payload=body.get("variants"),
            session=db,
        )
    except sb.StoryboardError as exc:
        raise _http_error(exc) from exc


@router.get("/variants/{set_id}")
def get_variants(set_id: str, current_user: models.User = Depends(require_admin),
                  db: Session = Depends(get_db)) -> dict[str, Any]:
    try:
        return variants.get_variant_set(set_id, session=db, include_docs=True)
    except sb.StoryboardError as exc:
        raise _http_error(exc) from exc


@router.post("/variants/{set_id}/select")
async def select_variant(
    set_id: str,
    request: Request,
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    body = await request.json()
    variant_id = str(body.get("variant_id") or "").strip()
    if not variant_id:
        raise HTTPException(status_code=422, detail={"error": {"code": "VARIANT_REQUIRED", "message": "Не передан variant_id"}})
    try:
        return variants.select_variant(
            set_id, variant_id, user_id=current_user.id,
            event_id=body.get("event_id"), session=db,
        )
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
