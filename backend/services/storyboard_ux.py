"""P6.3-UX: простой диалог «ОК», кнопки-предложения и видимый результат.

Сервис — единственный владелец UX-состояния поверх существующего P6.1–P6.3:
  * устойчивые предложения действия (draft/final) для conversation + user;
  * идемпотентные события согласия (кнопка UI или короткое «ОК» в чате);
  * автоматическая публикация draft-превью после завершения задания Cinema;
  * данные для визуальной раскадровки/плеера/сравнения версий.

Согласие не подменяется: proposal-event хранит реальное событие пользователя
(кнопка или сообщение), а не придуманную фразу координатора.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from database import SessionLocal
from models import (
    AgentTask,
    Artifact,
    CinemaStoryboardApproval,
    CinemaStoryboardFinalApproval,
    CinemaStoryboardPreview,
    CinemaStoryboardProject,
    CinemaStoryboardProposal,
    CinemaStoryboardProposalEvent,
    CinemaStoryboardRenderJob,
    CinemaStoryboardRevision,
    Conversation,
    Message,
)
from services import storyboard as sb
from services import storyboard_quality as quality

logger = logging.getLogger("contextus.storyboard_ux")

CONSENT_RE = re.compile(r"^(?:ок|ok|да|давай)\s*[.!…]*$", re.IGNORECASE)
_QUOTE_CHARS = ('"', "'", "«", "»", "“", "”", "„", "‟")
_CONDITIONAL_RE = re.compile(r"(?<!\w)(?:если|когда|при условии|unless|if)\b", re.IGNORECASE)
_NEGATION_RE = re.compile(
    r"(?<!\w)(?:не\s+надо|не\s+нужно|не\s+хочу|не\s+запускай|не\s+согласен|"
    r"не\s+согласна|нет|отмена|отмени|отменить|стоп|no|not|don't)\b",
    re.IGNORECASE,
)


def _session(session: Any | None = None):
    if session is not None:
        return session, False
    return SessionLocal(), True


def ensure_tables() -> None:
    from database import engine

    sb.ensure_tables()
    for model in (
        CinemaStoryboardProposal,
        CinemaStoryboardProposalEvent,
        CinemaStoryboardPreview,
    ):
        model.__table__.create(bind=engine, checkfirst=True)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _loads(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001
        return default


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _parse_short_consent(text: str | None) -> tuple[bool, str]:
    """Чистое короткое согласие целиком в сообщении.

    Вопрос, цитата, отрицание и условие согласием не являются и остаются
    обычным текстом/просьбой о правке.
    """
    raw = str(text or "").strip()
    if not raw:
        return False, "empty"
    if any(ch in raw for ch in _QUOTE_CHARS):
        return False, "quoted_text"
    if "?" in raw:
        return False, "question"
    if _CONDITIONAL_RE.search(raw):
        return False, "conditional"
    if _NEGATION_RE.search(raw):
        return False, "negation"
    if CONSENT_RE.fullmatch(raw):
        return True, "short_consent"
    return False, "not_short_consent"


def _camera_motion(camera: dict[str, Any] | None) -> str:
    cam = camera or {}
    preset = str(cam.get("preset") or "")
    if preset == "static":
        return "камера неподвижна"
    if preset == "arc":
        return "облёт"
    if preset == "dolly":
        start = cam.get("start") or {}
        end = cam.get("end") or {}
        r0 = start.get("radius_u")
        r1 = end.get("radius_u")
        try:
            if r0 is not None and r1 is not None:
                if float(r1) < float(r0):
                    return "приближение"
                if float(r1) > float(r0):
                    return "отдаление"
        except (TypeError, ValueError):
            pass
        return "проезд"
    return preset or "движение камеры"


def _camera_summary(camera: dict[str, Any] | None) -> str:
    cam = camera or {}
    start = cam.get("start") or {}
    end = cam.get("end") or {}
    parts = [_camera_motion(cam)]
    r0, r1 = start.get("radius_u"), end.get("radius_u")
    if r0 is not None and r1 is not None:
        parts.append(f"r {float(r0):.1f}→{float(r1):.1f}u")
    elif r0 is not None:
        parts.append(f"r {float(r0):.1f}u")
    fov = start.get("fov_deg")
    if fov is not None:
        parts.append(f"fov {float(fov):g}°")
    return ", ".join(parts)


def _shot_size_label(value: str | None) -> str:
    return {
        "extreme_close_up": "крупный план (деталь)",
        "close_up": "крупный план",
        "medium": "средний план",
        "wide": "общий план",
        "extreme_wide": "дальний план",
    }.get(str(value or ""), str(value or "план"))


def _clock(ms: int) -> str:
    total = max(0, int(ms or 0)) / 1000.0
    return f"{int(total // 60):02d}:{total % 60:04.1f}"


def _split_purpose(purpose: Any) -> tuple[str, str]:
    text = " ".join(str(purpose or "").split())
    if ":" in text:
        title, action = text.split(":", 1)
        title, action = title.strip(), action.strip()
        if title and action:
            return title, action
    return "", text


def _capitalize(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


def _motion_note(camera: dict[str, Any] | None) -> str | None:
    """Честная подсказка, если контрольные кадры плана будут почти одинаковыми."""
    cam = camera or {}
    preset = str(cam.get("preset") or "")
    if preset == "static":
        return "Камера неподвижна — композиция кадров почти не меняется."
    if preset == "dolly":
        start = cam.get("start") or {}
        end = cam.get("end") or {}
        try:
            r0, r1 = float(start.get("radius_u")), float(end.get("radius_u"))
            rel = abs(r1 - r0) / max(abs(r0), abs(r1), 1e-6)
            if rel < 0.2:
                return "Движение камеры небольшое — контрольные кадры плана будут мало отличаться."
        except (TypeError, ValueError):
            pass
    if preset == "arc":
        start = cam.get("start") or {}
        end = cam.get("end") or {}
        try:
            az0, az1 = float(start.get("azimuth_deg")), float(end.get("azimuth_deg"))
            if abs(az1 - az0) < 20:
                return "Облёт слишком короткий — контрольные кадры плана будут мало отличаться."
        except (TypeError, ValueError):
            pass
    return None


def _phase_motion_sentence(camera: dict[str, Any] | None, phase: str) -> str:
    motion = _camera_motion(camera)
    table = {
        "приближение": {
            "start": "Камера начинает приближение.",
            "middle": "Камера продолжает приближение.",
            "end": "Приближение завершается.",
        },
        "отдаление": {
            "start": "Камера начинает отходить.",
            "middle": "Камера продолжает отходить.",
            "end": "Отъезд завершается.",
        },
        "облёт": {
            "start": "Камера начинает облёт.",
            "middle": "Камера продолжает облёт.",
            "end": "Облёт завершается.",
        },
        "камера неподвижна": {
            "start": "Камера неподвижна.",
            "middle": "Камера неподвижна.",
            "end": "Камера неподвижна.",
        },
    }
    return table.get(motion, {}).get(
        phase,
        "Камера продолжает движение." if phase != "start" else "Камера начинает движение.",
    )


def _frame_action(
    shot: dict[str, Any],
    time_s: float,
    next_shot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Что происходит в конкретный момент плана — для подписи под кадром."""
    start_ms = int(shot.get("start_ms") or 0)
    end_ms = int(shot.get("end_ms") or 0)
    duration = max(1, end_ms - start_ms)
    try:
        rel = (float(time_s) * 1000.0 - start_ms) / duration
    except (TypeError, ValueError):
        rel = 0.0
    rel = max(0.0, min(1.0, rel))
    if rel < 0.2:
        phase, label = "start", "Начало плана"
    elif rel > 0.8:
        phase, label = "end", "К концу плана"
    else:
        phase, label = "middle", "Середина плана"
    _title, action = _split_purpose(shot.get("purpose"))
    base = _capitalize(action or str(shot.get("purpose") or shot.get("shot_id") or "План")).rstrip(".")
    sentence = _phase_motion_sentence(shot.get("camera"), phase)
    tail = ""
    if phase == "end":
        if next_shot:
            tail = f" Дальше — склейка к плану {next_shot.get('index')}."
        else:
            tail = " Финальная точка ролика."
    return {
        "phase": phase,
        "phase_label": label,
        "phase_progress": round(rel, 3),
        "action": f"{label}: {base}. {sentence}{tail}",
    }


def _build_script(doc: dict[str, Any], shots: list[dict[str, Any]]) -> dict[str, Any]:
    steps = []
    for shot in shots:
        title, action = _split_purpose(shot.get("purpose"))
        steps.append({
            "index": shot.get("index"),
            "shot_id": shot.get("shot_id"),
            "start_ms": shot.get("start_ms"),
            "end_ms": shot.get("end_ms"),
            "time_label": f"{_clock(int(shot.get('start_ms') or 0))}–{_clock(int(shot.get('end_ms') or 0))}",
            "title": title,
            "action": action or str(shot.get("purpose") or ""),
            "purpose": shot.get("purpose"),
            "shot_size_label": shot.get("shot_size_label"),
            "camera_motion": shot.get("camera_motion"),
            "camera_summary": shot.get("camera_summary"),
            "motion_note": _motion_note(shot.get("camera")),
        })
    return {
        "logline": doc.get("logline"),
        "visual_intent": doc.get("visual_intent"),
        "duration_ms": int(doc.get("duration_ms") or 15000),
        "steps": steps,
    }


def _enrich_preview_frames(
    preview: dict[str, Any] | None,
    shots: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not preview:
        return preview
    by_id = {str(s.get("shot_id")): (i, s) for i, s in enumerate(shots)}
    frames = []
    for frame in preview.get("frames") or []:
        shot_info = by_id.get(str(frame.get("shot_id")))
        if not shot_info:
            frames.append(frame)
            continue
        index, shot = shot_info
        next_shot = shots[index + 1] if index + 1 < len(shots) else None
        item = dict(frame)
        item.update(_frame_action(shot, float(frame.get("time_s") or 0), next_shot))
        frames.append(item)
    out = dict(preview)
    out["frames"] = frames
    return out


def _serialize_shot(shot: dict[str, Any], index: int) -> dict[str, Any]:
    camera = shot.get("camera") or {}
    lighting = shot.get("lighting") or {}
    start = camera.get("start") or {}
    end = camera.get("end") or {}
    return {
        "index": index + 1,
        "shot_id": shot.get("shot_id"),
        "purpose": shot.get("purpose"),
        "duration_ms": int(shot.get("duration_ms") or 0),
        "start_ms": int(shot.get("start_ms") or 0),
        "end_ms": int(shot.get("end_ms") or 0),
        "shot_size": shot.get("shot_size"),
        "shot_size_label": _shot_size_label(shot.get("shot_size")),
        "transition": shot.get("transition"),
        "camera": camera,
        "camera_motion": _camera_motion(camera),
        "camera_summary": _camera_summary(camera),
        "camera_start": start,
        "camera_end": end,
        "lighting": lighting,
    }


def _revision_changes(
    previous_doc: dict[str, Any] | None, doc: dict[str, Any]
) -> dict[str, Any]:
    """Кратко перечисляет реальные изменения между соседними revision."""
    if not previous_doc:
        return {"changed_shot_ids": [], "changes": []}
    prev_shots = {s.get("shot_id"): s for s in previous_doc.get("shots") or []}
    changes: list[dict[str, Any]] = []
    changed_ids: list[str] = []
    for index, shot in enumerate(doc.get("shots") or []):
        sid = shot.get("shot_id")
        prev = prev_shots.get(sid)
        if not prev:
            continue
        items: list[dict[str, str]] = []
        if int(prev.get("duration_ms") or 0) != int(shot.get("duration_ms") or 0):
            items.append({
                "label": "Длительность",
                "from": f"{float(prev.get('duration_ms') or 0) / 1000:g} с",
                "to": f"{float(shot.get('duration_ms') or 0) / 1000:g} с",
            })
        if str(prev.get("shot_size") or "") != str(shot.get("shot_size") or ""):
            items.append({
                "label": "Крупность",
                "from": _shot_size_label(prev.get("shot_size")),
                "to": _shot_size_label(shot.get("shot_size")),
            })
        if str(prev.get("purpose") or "") != str(shot.get("purpose") or ""):
            items.append({"label": "Что видим", "from": str(prev.get("purpose") or ""), "to": str(shot.get("purpose") or "")})
        prev_cam = prev.get("camera") or {}
        cam = shot.get("camera") or {}
        if prev_cam != cam:
            items.append({
                "label": "Камера",
                "from": _camera_summary(prev_cam),
                "to": _camera_summary(cam),
            })
        prev_light = prev.get("lighting") or {}
        light = shot.get("lighting") or {}
        if prev_light != light:
            items.append({
                "label": "Свет",
                "from": f"key {prev_light.get('key_intensity')} / {prev_light.get('key_direction_deg')}°",
                "to": f"key {light.get('key_intensity')} / {light.get('key_direction_deg')}°",
            })
        if items:
            changed_ids.append(str(sid))
            changes.append({"shot_id": sid, "shot_index": index + 1, "items": items})
    if (previous_doc.get("audio") or {}) != (doc.get("audio") or {}):
        changes.append({
            "shot_id": None,
            "shot_index": None,
            "items": [{"label": "Звук", "from": _dumps(previous_doc.get("audio")), "to": _dumps(doc.get("audio"))}],
        })
    return {"changed_shot_ids": changed_ids, "changes": changes}


def _latest_assistant_message_id(db, conversation_id: str) -> str | None:
    row = (
        db.query(Message.id)
        .filter(Message.conversation_id == conversation_id, Message.role == "assistant")
        .order_by(Message.timestamp.desc())
        .first()
    )
    return row[0] if row else None


def _artifact_url(artifact_id: str) -> str:
    return f"/api/artifacts/{artifact_id}/content"


def _preview_artifacts(db, project_id: str, revision: int, job_id: str):
    """Существующие storyboard-артефакты конкретного задания (без P5-дублей)."""
    rows = (
        db.query(Artifact)
        .filter(Artifact.deleted_at.is_(None), Artifact.meta.like(f"%{job_id}%"))
        .order_by(Artifact.created_at)
        .all()
    )
    out: dict[str, list[dict[str, Any]]] = {"contact_sheet": [], "control_frame": [], "video": []}
    for row in rows:
        meta = _loads(row.meta, {}) or {}
        if meta.get("job_id") != job_id:
            continue
        if str(meta.get("project_id") or "") != project_id:
            continue
        try:
            if int(meta.get("revision") or 0) != int(revision):
                continue
        except (TypeError, ValueError):
            continue
        role = str(meta.get("role") or "")
        if role not in out:
            continue
        out[role].append({
            "artifact_id": row.id,
            "title": row.title,
            "kind": row.kind,
            "mime": row.mime,
            "size_bytes": row.size_bytes,
            "url": _artifact_url(row.id),
            "role": role,
            "frame": meta.get("frame"),
            "shot_id": meta.get("shot_id"),
            "job_id": job_id,
            "project_id": project_id,
            "revision": int(revision),
        })
    return out


def _preview_to_dict(row: CinemaStoryboardPreview) -> dict[str, Any]:
    video = _loads(row.video_json, None)
    qa = _loads(row.qa_json, None)
    gate = (qa or {}).get("quality_gate") if isinstance(qa, dict) else None
    if not isinstance(gate, dict) and isinstance(qa, dict) and qa.get("dark_frames"):
        gate = {
            "ok": False,
            "blocked": True,
            "available": True,
            "errors": [{
                "code": "QA_TOO_DARK",
                "message": "Проверка отмечает тёмный кадр — черновик не принят гейтом качества.",
            }],
            "metrics": {"dark_frames": qa.get("dark_frames")},
            "note": "Гейт качества: черновик не принят — тёмный кадр",
        }
    blocked = bool((gate or {}).get("blocked") or (gate or {}).get("ok") is False)
    if isinstance(qa, dict) and isinstance(gate, dict) and not isinstance(qa.get("quality_gate"), dict):
        qa["quality_gate"] = gate
    return {
        "job_id": row.job_id,
        "revision": row.revision,
        "storyboard_hash": row.storyboard_hash,
        "artifacts": _loads(row.artifacts_json, []),
        "frames": _loads(row.frames_json, []),
        "video": video,
        "contact_sheet": _loads(row.contact_sheet_json, None),
        "qa": qa,
        "quality_gate": gate,
        "ready": bool(video) and not blocked,
        "synced_at": _iso(row.synced_at),
        "error": (qa or {}).get("publish_error") if isinstance(qa, dict) else None,
    }


def _qa_summary(job_id: str, doc: dict[str, Any], fps: float, frames: list[dict[str, Any]]) -> dict[str, Any]:
    try:
        from services import storyboard_render as bridge

        cinema_service, cinema_config, cinema_jobs, cinema_qa, _cinema_storyboard, CinemaError = bridge._cinema()
        out_dir, manifest = cinema_jobs.resolve_job(job_id)
        spec = cinema_config.spec_from_manifest(manifest)
        report = cinema_qa.analyze_output_dir(
            Path(out_dir).resolve(), spec, manifest, job_id=job_id, write_report=False,
        )
        findings = []
        for item in report.get("findings") or []:
            findings.append({
                "frame": item.get("frame"),
                "resolved": bool(item.get("resolved")),
                "defect": item.get("defect"),
                "severity": item.get("severity"),
                "source": item.get("source"),
                "note": item.get("note"),
            })
        gate = quality.evaluate_qa_gate(report)
        dark = sorted(set(
            [
                int(f["frame"]) for f in findings
                if f.get("defect") == "underexposed" and f.get("frame") is not None and not f.get("resolved")
            ]
            + [
                int(x) for x in ((gate.get("metrics") or {}).get("dark_frames") or [])
                if x is not None
            ]
        ))
        ranges = []
        try:
            ranges = sb.frame_ranges(doc.get("shots") or [], fps if fps > 0 else 30.0)
        except Exception:  # noqa: BLE001
            ranges = []
        def shot_for(frame_no: int) -> str | None:
            for item in ranges:
                if int(item.get("first_frame") or 0) <= frame_no <= int(item.get("last_frame") or 0):
                    return str(item.get("shot_id"))
            # fallback по опубликованным контрольным кадрам
            for fr in frames:
                if int(fr.get("frame") or 0) == frame_no and fr.get("shot_id"):
                    return str(fr["shot_id"])
            return None
        dark_shots = sorted({sid for sid in (shot_for(f) for f in dark) if sid})
        gate.setdefault("metrics", {})["dark_frames"] = dark
        gate["metrics"]["dark_shots"] = dark_shots
        for err in gate.get("errors") or []:
            if err.get("code") == "QA_TOO_DARK":
                err.setdefault("details", {})["dark_frames"] = dark
                err["details"]["dark_shots"] = dark_shots
        note = gate.get("note") or (
            "Проверка отмечает тёмный кадр"
            if dark
            else ("Техническая проверка: pass" if report.get("verdict") == "pass" else f"Техническая проверка: {report.get('verdict')}")
        )
        return {
            "verdict": report.get("verdict"),
            "integrity_ok": (report.get("integrity") or {}).get("ok"),
            "findings": findings,
            "dark_frames": dark,
            "dark_shots": dark_shots,
            "quality_gate": gate,
            "thresholds": report.get("thresholds") or {},
            "note": note,
            "review_frames": report.get("review_frames") or [],
            "max_auto_corrections_per_cycle": quality.MAX_REWORK_ROUNDS,
            "auto_corrections_applied": 0,
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("storyboard ux: QA недоступна для %s: %s", job_id, exc)
        return {
            "verdict": "unavailable",
            "integrity_ok": None,
            "findings": [],
            "dark_frames": [],
            "dark_shots": [],
            "quality_gate": {
                "ok": None,
                "blocked": False,
                "available": False,
                "errors": [],
                "metrics": {},
                "note": "Проверка пока недоступна",
            },
            "note": "Проверка пока недоступна",
            "error": f"{type(exc).__name__}: {exc}",
        }


def ensure_preview_view(
    db,
    project: CinemaStoryboardProject,
    rev_row: CinemaStoryboardRevision,
    *,
    job_id: str | None = None,
    task_id: str | None = None,
) -> dict[str, Any] | None:
    """Вернуть (и при необходимости опубликовать/закэшировать) видимый draft."""
    job = None
    if job_id:
        job = (
            db.query(CinemaStoryboardRenderJob)
            .filter(
                CinemaStoryboardRenderJob.project_id == project.id,
                CinemaStoryboardRenderJob.revision == rev_row.revision,
                CinemaStoryboardRenderJob.job_id == job_id,
                CinemaStoryboardRenderJob.profile.in_(("draft", "preview")),
                CinemaStoryboardRenderJob.state == "succeeded",
            )
            .first()
        )
    else:
        job = (
            db.query(CinemaStoryboardRenderJob)
            .filter(
                CinemaStoryboardRenderJob.project_id == project.id,
                CinemaStoryboardRenderJob.revision == rev_row.revision,
                CinemaStoryboardRenderJob.profile.in_(("draft", "preview")),
                CinemaStoryboardRenderJob.state == "succeeded",
            )
            .order_by(CinemaStoryboardRenderJob.created_at.desc())
            .first()
        )
    if not job or not job.job_id:
        return None
    existing = (
        db.query(CinemaStoryboardPreview)
        .filter(
            CinemaStoryboardPreview.project_id == project.id,
            CinemaStoryboardPreview.revision == rev_row.revision,
            CinemaStoryboardPreview.job_id == job.job_id,
        )
        .first()
    )
    if existing is not None:
        return _preview_to_dict(existing)

    doc = _loads(rev_row.storyboard_json, {}) or {}
    grouped = _preview_artifacts(db, project.id, rev_row.revision, job.job_id)
    publish_error = None
    if not grouped["video"] or not grouped["control_frame"]:
        artifact_task = task_id or project.created_by_task_id or project.active_task_id
        if artifact_task and db.query(AgentTask.id).filter(AgentTask.id == artifact_task).first():
            try:
                sb.publish_preview(
                    project.id,
                    revision=rev_row.revision,
                    job_id=job.job_id,
                    include_video=True,
                    task_id=artifact_task,
                )
                db.expire_all()
                grouped = _preview_artifacts(db, project.id, rev_row.revision, job.job_id)
            except Exception as exc:  # noqa: BLE001
                publish_error = f"{type(exc).__name__}: {exc}"
                logger.warning("storyboard ux: не удалось опубликовать preview %s: %s", job.job_id, exc)
        else:
            publish_error = "Нет задачи-владельца для публикации превью"
    # fps из live-статуса Cinema (fallback 6)
    fps = 6.0
    try:
        from services import storyboard_render as bridge

        live = bridge.job_status(job.job_id)
        fps = float(((live.get("video") or {}).get("fps")) or 6.0)
    except Exception:  # noqa: BLE001
        fps = 6.0
    frames: list[dict[str, Any]] = []
    for fr in sorted(grouped["control_frame"], key=lambda a: int(a.get("frame") or 0)):
        frame_no = int(fr.get("frame") or 0)
        time_s = round(max(0.0, (frame_no - 1) / fps), 3) if fps > 0 else 0.0
        item = dict(fr)
        item["frame"] = frame_no
        item["time_s"] = time_s
        item["time_label"] = f"{int(time_s // 60):02d}:{time_s % 60:04.1f}"
        frames.append(item)
    video = grouped["video"][-1] if grouped["video"] else None
    contact = grouped["contact_sheet"][-1] if grouped["contact_sheet"] else None
    qa = _qa_summary(job.job_id, doc, fps, frames)
    if publish_error:
        qa["publish_error"] = publish_error
    artifacts_all = [*grouped["contact_sheet"], *frames, *grouped["video"]]
    row = CinemaStoryboardPreview(
        project_id=project.id,
        revision=rev_row.revision,
        storyboard_hash=rev_row.storyboard_hash,
        job_id=job.job_id,
        artifacts_json=_dumps(artifacts_all),
        frames_json=_dumps(frames),
        video_json=_dumps(video) if video else None,
        contact_sheet_json=_dumps(contact) if contact else None,
        qa_json=_dumps(qa),
        synced_at=datetime.utcnow(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _preview_to_dict(row)


def _proposal_to_dict(row: CinemaStoryboardProposal) -> dict[str, Any]:
    return {
        "id": row.id,
        "conversation_id": row.conversation_id,
        "user_id": row.user_id,
        "project_id": row.project_id,
        "revision": row.revision,
        "storyboard_hash": row.storyboard_hash,
        "action": row.action,
        "status": row.status,
        "title": row.title,
        "prompt": row.prompt,
        "card_message_id": row.card_message_id,
        "draft_job_id": row.draft_job_id,
        "estimate_text": row.estimate_text,
        "quality_note": row.quality_note,
        "result": _loads(row.result_json, None),
        "decision_source": row.decision_source,
        "decided_by": row.decided_by,
        "decision_text": row.decision_text,
        "decided_at": _iso(row.decided_at),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _supersede_active(db, project_id: str, keep_id: str | None = None) -> None:
    rows = (
        db.query(CinemaStoryboardProposal)
        .filter(CinemaStoryboardProposal.project_id == project_id, CinemaStoryboardProposal.status == "active")
        .all()
    )
    for row in rows:
        if keep_id and row.id == keep_id:
            continue
        row.status = "superseded"
        row.updated_at = datetime.utcnow()


def _ensure_proposal(
    db,
    project: CinemaStoryboardProject,
    rev_row: CinemaStoryboardRevision,
    action: str,
    *,
    conversation_id: str,
    user_id: int | None,
    preview: dict[str, Any] | None = None,
) -> CinemaStoryboardProposal:
    existing = (
        db.query(CinemaStoryboardProposal)
        .filter(
            CinemaStoryboardProposal.project_id == project.id,
            CinemaStoryboardProposal.revision == rev_row.revision,
            CinemaStoryboardProposal.action == action,
        )
        .first()
    )
    if existing is not None:
        # не переписываем уже принятое/устаревшее событие; активному обновляем карточку
        if existing.status == "active":
            existing.conversation_id = conversation_id
            if user_id is not None:
                existing.user_id = user_id
            existing.storyboard_hash = rev_row.storyboard_hash
        return existing
    _supersede_active(db, project.id)
    title, prompt = {
        "draft": ("Сделать черновик по этому плану?", "Сделать черновик по этому плану?"),
        "final": ("Сделать финальное видео?", "Сделать финальное видео?"),
    }.get(action, (action, action))
    estimate = None
    quality_note = None
    draft_job_id = None
    if action == "final" and preview:
        draft_job_id = preview.get("job_id")
        cap = sb.capabilities()
        estimate = ((cap.get("render") or {}).get("final") or {}).get("estimated_time_note") or "время пока неизвестно"
        qa = preview.get("qa") or {}
        if qa.get("note"):
            quality_note = qa.get("note")
            if qa.get("dark_frames"):
                quality_note += f" (кадры {', '.join(str(x) for x in qa['dark_frames'])}; техническая проверка: {qa.get('verdict')})"
    row = CinemaStoryboardProposal(
        id=str(uuid.uuid4()),
        conversation_id=conversation_id,
        user_id=user_id,
        project_id=project.id,
        revision=rev_row.revision,
        storyboard_hash=rev_row.storyboard_hash,
        action=action,
        status="active",
        title=title,
        prompt=prompt,
        card_message_id=_latest_assistant_message_id(db, conversation_id),
        draft_job_id=draft_job_id,
        estimate_text=estimate,
        quality_note=quality_note,
        payload_json=_dumps({"action": action, "revision": rev_row.revision}),
    )
    db.add(row)
    db.flush()
    return row


def _projects_for_conversation(db, conversation_id: str) -> list[CinemaStoryboardProject]:
    task_ids = [
        r[0]
        for r in db.query(AgentTask.id).filter(AgentTask.conversation_id == conversation_id).all()
    ]
    ids: set[str] = set()
    if task_ids:
        rows = (
            db.query(CinemaStoryboardProject)
            .filter(
                (CinemaStoryboardProject.created_by_task_id.in_(task_ids))
                | (CinemaStoryboardProject.active_task_id.in_(task_ids))
            )
            .all()
        )
        ids.update(p.id for p in rows)
    prop_ids = [
        r[0]
        for r in db.query(CinemaStoryboardProposal.project_id)
        .filter(CinemaStoryboardProposal.conversation_id == conversation_id)
        .all()
    ]
    if prop_ids:
        rows = db.query(CinemaStoryboardProject).filter(CinemaStoryboardProject.id.in_(prop_ids)).all()
        ids.update(p.id for p in rows)
    if not ids:
        return []
    return (
        db.query(CinemaStoryboardProject)
        .filter(CinemaStoryboardProject.id.in_(ids))
        .order_by(CinemaStoryboardProject.created_at)
        .all()
    )


def conversation_agent_context(
    conversation_id: str,
    user_id: int | None = None,
    *,
    session: Any | None = None,
) -> str:
    """Короткий системный контекст для LLM: проекты раскадровки только этой беседы.

    Нужен для обычной адресной правки («второй план спокойнее и длиннее») без
    копирования project_id. Сервер сам привязывает проект к беседе; модель не
    выбирает проекты из других бесед и не просит пользователя вставлять ID.
    """
    db, own = _session(session)
    try:
        ensure_tables()
        projects = _projects_for_conversation(db, conversation_id)
        if not projects:
            return ""
        lines = [
            "=== КОНТЕКСТ РАСКАДРОВКИ ТЕКУЩЕЙ БЕСЕДЫ ===",
            "Сервер привязал к этой беседе следующие проекты раскадровки "
            "(проекты других бесед не используй):",
        ]
        for project in projects:
            brief = (project.normalized_brief or project.original_request or "Творческий заказ")
            brief = " ".join(str(brief).split())[:140]
            lines.append(
                f"- project_id={project.id}; revision={project.current_revision}; "
                f"status={project.status}; latest_hash={project.latest_hash}; brief={brief!r}"
            )
        if len(projects) == 1:
            lines.append(
                "Если пользователь обычными словами просит показать, изменить или продолжить "
                "раскадровку/черновик — используй этот project_id и не проси пользователя его указать."
            )
        else:
            lines.append(
                "Если пользователь не назвал проект, выбери подходящий по смыслу и статусу или "
                "коротко перечисли названия/статусы проектов; не проси копировать ID."
            )
        lines.append("===============================================")
        return "\n".join(lines)
    finally:
        if own:
            db.close()


def _job_brief(job: dict[str, Any]) -> dict[str, Any]:
    out = {
        "job_id": job.get("job_id"),
        "profile": job.get("profile"),
        "revision": job.get("revision"),
        "state": job.get("state"),
        "phase": job.get("phase"),
        "frames_total": job.get("frames_total"),
        "frames_done": job.get("frames_done"),
        "frames_verified": job.get("frames_verified"),
        "progress": job.get("progress"),
        "elapsed_s": job.get("elapsed_s"),
        "error": job.get("error"),
        "output_dir": job.get("output_dir"),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
    }
    video = job.get("video")
    if isinstance(video, dict):
        out["video"] = {
            "codec": video.get("codec"),
            "width": video.get("width"),
            "height": video.get("height"),
            "fps": video.get("fps"),
            "frames": video.get("frames"),
            "duration_s": video.get("duration_s"),
            "size_bytes": video.get("size_bytes"),
            "decode_ok": video.get("decode_ok"),
        }
    return out


def _sync_and_build_project(
    db,
    project: CinemaStoryboardProject,
    conversation: Conversation,
    user_id: int | None,
) -> dict[str, Any]:
    pid = project.id
    # Обновляем live-состояние задания и производственный статус (как в MCP get).
    try:
        sb.get_project(pid, session=db)
    except Exception as exc:  # noqa: BLE001
        logger.warning("storyboard ux: get_project(%s): %s", pid, exc)
        db.rollback()
    jobs: list[dict[str, Any]] = []
    try:
        jobs = sb._render_jobs_for_project(db, pid)
    except Exception as exc:  # noqa: BLE001
        logger.warning("storyboard ux: render jobs(%s): %s", pid, exc)
    db.expire_all()
    project = db.query(CinemaStoryboardProject).filter_by(id=pid).populate_existing().first()
    if project is None:
        return {}
    rev_rows = (
        db.query(CinemaStoryboardRevision)
        .filter(CinemaStoryboardRevision.project_id == pid)
        .order_by(CinemaStoryboardRevision.revision)
        .all()
    )
    docs = {r.revision: (_loads(r.storyboard_json, {}) or {}) for r in rev_rows}
    previews: dict[int, dict[str, Any]] = {}
    jobs_by_rev: dict[int, list[dict[str, Any]]] = {}
    for job in jobs:
        jobs_by_rev.setdefault(int(job.get("revision") or 0), []).append(job)
    for rev_row in rev_rows:
        succeeded = [
            j for j in jobs_by_rev.get(rev_row.revision, [])
            if j.get("profile") in ("draft", "preview") and j.get("state") == "succeeded" and j.get("job_id")
        ]
        succeeded.sort(key=lambda j: str(j.get("created_at") or ""), reverse=True)
        if succeeded:
            preview = ensure_preview_view(
                db,
                project,
                rev_row,
                job_id=str(succeeded[0]["job_id"]),
                task_id=project.created_by_task_id,
            )
            if preview:
                previews[rev_row.revision] = preview
        # после публикации объект project мог истечь — перечитаем
        db.expire_all()
        project = db.query(CinemaStoryboardProject).filter_by(id=pid).populate_existing().first()
        if project is None:
            return {}
    # Актуальное предложение действия и инвалидация старых.
    current_rev = project.current_revision
    current_rev_row = next((r for r in rev_rows if r.revision == current_rev), None)
    desired: CinemaStoryboardProposal | None = None
    if current_rev_row and project.status == "awaiting_approval":
        desired = _ensure_proposal(
            db, project, current_rev_row, "draft",
            conversation_id=conversation.id, user_id=user_id,
        )
    elif current_rev_row and project.status == "review":
        preview = previews.get(current_rev)
        preview_gate = ((preview or {}).get("qa") or {}).get("quality_gate") if preview else None
        preview_blocked = bool(
            (preview_gate or {}).get("blocked")
            or (preview_gate or {}).get("ok") is False
            or ((preview or {}).get("qa") or {}).get("dark_frames")
        )
        if preview and preview.get("ready") and not preview_blocked:
            desired = _ensure_proposal(
                db, project, current_rev_row, "final",
                conversation_id=conversation.id, user_id=user_id, preview=preview,
            )
    if desired is not None:
        keep_id = desired.id if desired.status == "active" else None
        # если desired уже accepted, остальные активные всё равно устарели
        for row in (
            db.query(CinemaStoryboardProposal)
            .filter(CinemaStoryboardProposal.project_id == pid, CinemaStoryboardProposal.status == "active")
            .all()
        ):
            if row.id != keep_id:
                row.status = "superseded"
                row.updated_at = datetime.utcnow()
    else:
        _supersede_active(db, pid)
    db.commit()

    # Собираем данные версий для UI.
    revisions_out: list[dict[str, Any]] = []
    prev_doc: dict[str, Any] | None = None
    for rev_row in rev_rows:
        doc = docs.get(rev_row.revision) or {}
        shots = [_serialize_shot(s, i) for i, s in enumerate(doc.get("shots") or [])]
        approval = sb._approval_for(db, pid, rev_row.revision)
        rev_jobs = jobs_by_rev.get(rev_row.revision, [])
        preview = _enrich_preview_frames(previews.get(rev_row.revision), shots)
        revisions_out.append({
            "revision": rev_row.revision,
            "storyboard_hash": rev_row.storyboard_hash,
            "is_current": rev_row.revision == project.current_revision,
            "created_at": _iso(rev_row.created_at),
            "logline": doc.get("logline"),
            "visual_intent": doc.get("visual_intent"),
            "duration_ms": int(doc.get("duration_ms") or 15000),
            "aspect_ratio": doc.get("aspect_ratio") or "16:9",
            "shots": shots,
            "script": _build_script(doc, shots),
            "audio": doc.get("audio"),
            "unresolved_constraints": doc.get("unresolved_constraints") or [],
            "changes": _revision_changes(prev_doc, doc),
            "approval": sb._approval_dict(approval) if approval else None,
            "preview": preview,
            "render_jobs": [_job_brief(j) for j in rev_jobs],
        })
        prev_doc = doc
    proposals_rows = (
        db.query(CinemaStoryboardProposal)
        .filter(
            CinemaStoryboardProposal.project_id == pid,
            CinemaStoryboardProposal.conversation_id == conversation.id,
        )
        .order_by(CinemaStoryboardProposal.created_at)
        .all()
    )
    if user_id is not None:
        proposals_rows = [p for p in proposals_rows if p.user_id is None or p.user_id == user_id]
    proposals = [_proposal_to_dict(p) for p in proposals_rows]
    active = [p for p in proposals if p["status"] == "active"]
    active_proposal = active[-1] if active else None
    capabilities = sb.capabilities()
    final_cap = (capabilities.get("render") or {}).get("final") or {}
    current_preview = previews.get(project.current_revision) if project.current_revision else None
    current_quality_gate = (
        (current_preview or {}).get("quality_gate")
        or ((current_preview or {}).get("qa") or {}).get("quality_gate")
        if current_preview else None
    )
    current_quality_note = (
        (current_quality_gate or {}).get("note")
        or ((current_preview or {}).get("qa") or {}).get("note")
        if current_preview else None
    )
    try:
        from services import storyboard_variants as variants_service

        variant_set = variants_service.latest_variant_set_dict(db, pid)
    except Exception:  # noqa: BLE001 — P6.5 не должен ломать P6.3-UX
        variant_set = None
    return {
        "project_id": pid,
        "status": project.status,
        "current_revision": project.current_revision,
        "latest_hash": project.latest_hash,
        "title": (project.normalized_brief or project.original_request or "Творческий заказ")[:240],
        "original_request": project.original_request,
        "created_by_task_id": project.created_by_task_id,
        "active_task_id": project.active_task_id,
        "revisions": revisions_out,
        "current_preview": current_preview,
        "proposals": proposals,
        "active_proposal": active_proposal,
        "pending_approval": _proposal_approval_dict(db, pid, project.current_revision),
        "final_approval": _final_approval_dict(db, pid, project.current_revision),
        "final_estimate": final_cap.get("estimated_time_note") or "время пока неизвестно",
        "quality_note": current_quality_note,
        "quality_gate": current_quality_gate,
        "variant_set": variant_set,
        "capabilities": {
            "render_available": True,
            "phase": "P6.4-QG",
            "max_rework_rounds": quality.MAX_REWORK_ROUNDS,
            "auto_corrections_applied": 0,
        },
    }


def _proposal_approval_dict(db, project_id: str, revision: int | None):
    if revision is None:
        return None
    row = sb._approval_for(db, project_id, int(revision))
    return sb._approval_dict(row) if row else None


def _final_approval_dict(db, project_id: str, revision: int | None):
    if revision is None:
        return None
    row = sb._final_approval_for(db, project_id, int(revision))
    return sb._final_approval_dict(row) if row else None


def conversation_state(
    conversation_id: str,
    user_id: int | None,
    *,
    session: Any | None = None,
) -> dict[str, Any]:
    db, own = _session(session)
    try:
        ensure_tables()
        conversation = db.query(Conversation).filter(Conversation.id == conversation_id).first()
        if conversation is None:
            raise sb.StoryboardError("CONVERSATION_NOT_FOUND", f"Беседа {conversation_id} не найдена")
        if user_id is not None and conversation.user_id is None:
            conversation.user_id = user_id
            db.commit()
        projects = _projects_for_conversation(db, conversation_id)
        out = []
        for project in projects:
            item = _sync_and_build_project(db, project, conversation, user_id)
            if item:
                out.append(item)
        return {
            "ok": True,
            "conversation_id": conversation_id,
            "user_id": user_id,
            "generated_at": _iso(datetime.utcnow()),
            "projects": out,
        }
    finally:
        if own:
            db.close()


def _proposal_result_message(action: str, project_id: str, revision: int) -> str:
    if action == "draft":
        return (
            f"Принял выбор — делаю черновик версии {revision}. "
            "Ход работы и готовое видео появятся в карточке ниже автоматически."
        )
    if action == "final":
        return (
            f"Принял отдельное разрешение — запускаю финальное видео версии {revision}. "
            "Результат появится в карточке ниже."
        )
    return "Принял выбор."


def _record_event(
    db,
    proposal_id: str,
    conversation_id: str,
    user_id: int | None,
    *,
    event_id: str,
    source: str,
    text: str | None,
    task_id: str | None,
    message_id: str | None,
    result: dict[str, Any],
) -> None:
    db.add(CinemaStoryboardProposalEvent(
        event_id=event_id[:100],
        proposal_id=proposal_id,
        conversation_id=conversation_id,
        user_id=user_id,
        source=source,
        text=(text or "")[:2000] if text is not None else None,
        task_id=task_id,
        message_id=message_id,
        result_json=_dumps(result),
    ))


def accept_proposal(
    proposal_id: str,
    *,
    conversation_id: str | None = None,
    user_id: int | None,
    event_id: str,
    source: str = "button",
    text: str | None = None,
    task_id: str | None = None,
    session: Any | None = None,
) -> dict[str, Any]:
    """Принять реальное согласие пользователя по одному предложению действия."""
    db, own = _session(session)
    try:
        ensure_tables()
        event_id = str(event_id or "").strip() or str(uuid.uuid4())
        if not source:
            source = "button"
        existing_event = db.query(CinemaStoryboardProposalEvent).filter_by(event_id=event_id[:100]).first()
        if existing_event is not None:
            payload = _loads(existing_event.result_json, {}) or {}
            payload["idempotent"] = True
            return payload
        proposal = db.query(CinemaStoryboardProposal).filter(CinemaStoryboardProposal.id == proposal_id).first()
        if proposal is None:
            raise sb.StoryboardError("PROPOSAL_NOT_FOUND", "Предложение действия не найдено")
        if conversation_id and proposal.conversation_id != conversation_id:
            raise sb.StoryboardError(
                "PROPOSAL_CONVERSATION_MISMATCH",
                "Предложение относится к другой беседе",
                details={"proposal_conversation_id": proposal.conversation_id},
            )
        if user_id is not None and proposal.user_id is not None and int(proposal.user_id) != int(user_id):
            raise sb.StoryboardError(
                "PROPOSAL_FORBIDDEN",
                "Предложение относится к другому пользователю",
            )
        if proposal.status == "accepted":
            payload = _loads(proposal.result_json, {}) or {}
            payload["idempotent"] = True
            return payload
        if proposal.status != "active":
            raise sb.StoryboardError(
                "PROPOSAL_NOT_ACTIVE",
                f"Предложение уже неактуально (status={proposal.status})",
                details={"proposal_id": proposal.id, "status": proposal.status},
            )
        project = db.query(CinemaStoryboardProject).filter(CinemaStoryboardProject.id == proposal.project_id).first()
        if project is None:
            raise sb.StoryboardError("PROJECT_NOT_FOUND", "Проект предложения не найден")
        rev_row = (
            db.query(CinemaStoryboardRevision)
            .filter(
                CinemaStoryboardRevision.project_id == proposal.project_id,
                CinemaStoryboardRevision.revision == proposal.revision,
            )
            .first()
        )
        if (
            rev_row is None
            or project.current_revision != proposal.revision
            or rev_row.storyboard_hash != proposal.storyboard_hash
            or project.latest_hash != proposal.storyboard_hash
        ):
            proposal.status = "superseded"
            proposal.updated_at = datetime.utcnow()
            db.commit()
            raise sb.StoryboardError(
                "PROPOSAL_STALE_REVISION",
                "Предложение относится к устаревшей версии; показана карточка актуальной версии",
                details={"proposal_revision": proposal.revision, "current_revision": project.current_revision},
            )

        decision_text = (text or "").strip() if source == "chat" else "Событие кнопки «%s» (реальное действие пользователя)" % proposal.title
        if source in ("button", "chat") and not decision_text:
            decision_text = "Согласие пользователя по карточке"
        assistant_message: Message | None = None

        if proposal.action == "draft":
            if project.status != "awaiting_approval":
                raise sb.StoryboardError(
                    "PROPOSAL_NOT_ACTIVE",
                    f"Проект уже не ждёт согласования плана (status={project.status})",
                )
            approval = sb._approval_for(db, proposal.project_id, proposal.revision)
            if not approval or approval.status != "pending" or approval.storyboard_hash != rev_row.storyboard_hash:
                raise sb.StoryboardError(
                    "APPROVAL_NOT_FOUND",
                    "Нет ожидающей записи согласования этой версии",
                )
            try:
                approval.status = "approved"
                approval.decided_at = datetime.utcnow()
                approval.decided_by = "user"
                approval.decision_text = decision_text[:500]
                approval.task_id = task_id
                sb._set_status(project, "approved")
                enqueued = sb.enqueue_render(
                    proposal.project_id,
                    revision=proposal.revision,
                    storyboard_hash=proposal.storyboard_hash,
                    profile="draft",
                    task_id=task_id,
                    session=db,
                )
            except Exception:
                db.rollback()
                raise
            message = _proposal_result_message("draft", proposal.project_id, proposal.revision)
            result = {
                "ok": True,
                "idempotent": False,
                "action": "draft",
                "proposal_id": proposal.id,
                "project_id": proposal.project_id,
                "revision": proposal.revision,
                "storyboard_hash": proposal.storyboard_hash,
                "job_id": enqueued.get("job_id"),
                "job": enqueued,
                "message": message,
            }
        elif proposal.action == "final":
            if project.status != "review":
                raise sb.StoryboardError(
                    "PROPOSAL_NOT_ACTIVE",
                    f"Final доступен только после готового черновика (status={project.status})",
                )
            preview = ensure_preview_view(
                db, project, rev_row, job_id=proposal.draft_job_id, task_id=project.created_by_task_id,
            )
            if not preview or not preview.get("ready") or not preview.get("video"):
                raise sb.StoryboardError(
                    "FINAL_REQUIRES_DRAFT_REVIEW",
                    "Нет показанного черновика с видео для отдельного разрешения final",
                )
            base_approval = sb._approval_for(db, proposal.project_id, proposal.revision)
            if not base_approval or base_approval.status != "approved":
                raise sb.StoryboardError("APPROVAL_REQUIRED", "Сначала нужно действующее согласие на эту версию")
            row = sb._final_approval_for(db, proposal.project_id, proposal.revision)
            if row is None:
                row = CinemaStoryboardFinalApproval(
                    project_id=proposal.project_id,
                    revision=proposal.revision,
                    storyboard_hash=rev_row.storyboard_hash,
                )
                db.add(row)
            row.storyboard_hash = rev_row.storyboard_hash
            row.draft_job_id = preview.get("job_id") or proposal.draft_job_id
            row.status = "approved"
            row.decided_at = datetime.utcnow()
            row.decided_by = "user"
            row.decision_text = decision_text[:500]
            row.task_id = task_id
            db.flush()
            try:
                enqueued = sb.enqueue_render(
                    proposal.project_id,
                    revision=proposal.revision,
                    storyboard_hash=proposal.storyboard_hash,
                    profile="final",
                    task_id=task_id,
                    session=db,
                )
            except Exception:
                db.rollback()
                raise
            message = _proposal_result_message("final", proposal.project_id, proposal.revision)
            result = {
                "ok": True,
                "idempotent": False,
                "action": "final",
                "proposal_id": proposal.id,
                "project_id": proposal.project_id,
                "revision": proposal.revision,
                "storyboard_hash": proposal.storyboard_hash,
                "job_id": enqueued.get("job_id"),
                "job": enqueued,
                "final_approval": _final_approval_dict(db, proposal.project_id, proposal.revision),
                "message": message,
            }
        else:
            raise sb.StoryboardError("PROPOSAL_INVALID_ACTION", f"Неизвестное действие предложения: {proposal.action}")

        message_id = None
        if source == "button":
            assistant_message = Message(conversation_id=proposal.conversation_id, role="assistant", content=message)
            db.add(assistant_message)
            db.flush()
            message_id = assistant_message.id
            result["assistant_message_id"] = message_id
        proposal.status = "accepted"
        proposal.decision_event_id = event_id[:100]
        proposal.decision_source = source
        proposal.decided_by = "user"
        proposal.decision_text = decision_text[:500]
        proposal.decision_task_id = task_id
        proposal.decided_at = datetime.utcnow()
        proposal.result_json = _dumps(result)
        proposal.updated_at = datetime.utcnow()
        _record_event(
            db, proposal.id, proposal.conversation_id, user_id,
            event_id=event_id, source=source, text=text, task_id=task_id,
            message_id=message_id, result=result,
        )
        db.commit()
        return result
    finally:
        if own:
            db.close()


def resolve_chat_consent(
    conversation_id: str,
    user_id: int | None,
    text: str,
    *,
    task_id: str | None = None,
    session: Any | None = None,
) -> dict[str, Any]:
    """Обработать чистое короткое «ОК» в чате.

    Возвращает handled=False для обычных сообщений; handled=True для события
    согласия или честного отказа, если предложения нет.
    """
    is_consent, reason = _parse_short_consent(text)
    if not is_consent:
        return {"handled": False, "kind": "not_consent", "reason": reason}
    db, own = _session(session)
    try:
        ensure_tables()
        # Если в беседе вообще нет storyboard-истории, не вмешиваемся в обычный чат.
        has_any = bool(_projects_for_conversation(db, conversation_id)) or bool(
            db.query(CinemaStoryboardProposal.id).filter(CinemaStoryboardProposal.conversation_id == conversation_id).first()
        )
        if not has_any:
            return {"handled": False, "kind": "no_storyboard_context"}
        state = conversation_state(conversation_id, user_id, session=db)
        active: list[str] = []
        titles: list[str] = []
        for proj in state.get("projects") or []:
            for prop in proj.get("proposals") or []:
                if prop.get("status") == "active":
                    active.append(prop["id"])
                    titles.append(prop.get("title") or "предложение")
        if not active:
            return {
                "handled": True,
                "kind": "no_proposal",
                "content": "Сейчас нет актуального предложения действия, которое можно подтвердить. Опишите, что сделать.",
            }
        if len(active) > 1:
            return {
                "handled": True,
                "kind": "ambiguous",
                "proposal_ids": active,
                "content": "В этой беседе несколько актуальных предложений — выберите нужную карточку ниже: " + "; ".join(titles),
            }
        proposal_id = active[0]
        event_id = f"chat:{task_id or uuid.uuid4()}"
        try:
            result = accept_proposal(
                proposal_id,
                conversation_id=conversation_id,
                user_id=user_id,
                event_id=event_id,
                source="chat",
                text=str(text or "").strip(),
                task_id=task_id,
                session=db,
            )
        except sb.StoryboardError as exc:
            return {
                "handled": True,
                "kind": "error",
                "proposal_id": proposal_id,
                "error": exc.as_dict(),
                "content": f"Не удалось выполнить выбор: {exc.message}",
            }
        return {
            "handled": True,
            "kind": "accepted",
            "proposal_id": proposal_id,
            "result": result,
            "content": result.get("message") or "Выбор принят.",
        }
    finally:
        if own:
            db.close()
