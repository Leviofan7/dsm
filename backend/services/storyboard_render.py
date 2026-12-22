"""P6.2: мост storyboard DSM → существующий сервис/очередь Cinema.

Никакого второго рендерера/очереди: создаётся типизированная сцена
`orbit_storyboard` в Cinema, задание ставится через `cinema.mcp_service.render`,
а контрольные кадры/черновик публикуются в артефакты DSM.
"""

from __future__ import annotations

import io
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from database import SessionLocal
from services import artifacts as artifacts_service

logger = logging.getLogger("contextus.storyboard_render")

CINEMA_ROOT = Path(
    os.getenv("CINEMA_MCP_ROOT", "/home/ai-line/Projects/cinema-mcp")
).resolve()


def _cinema():
    """Ленивый импорт Cinema; ошибка возвращается структурированно."""
    from services import storyboard as sb

    if str(CINEMA_ROOT) not in sys.path:
        sys.path.insert(0, str(CINEMA_ROOT))
    try:
        from cinema import config as cinema_config
        from cinema import jobs as cinema_jobs
        from cinema import mcp_service as cinema_service
        from cinema import qa as cinema_qa
        from cinema import storyboard as cinema_storyboard
        from cinema.errors import CinemaError
    except Exception as exc:  # noqa: BLE001
        raise sb.StoryboardError(
            "CINEMA_UNAVAILABLE",
            f"Cinema недоступен для storyboard-рендера: {type(exc).__name__}: {exc}",
            details={"cinema_root": str(CINEMA_ROOT)},
        )
    return cinema_service, cinema_config, cinema_jobs, cinema_qa, cinema_storyboard, CinemaError


def ensure_scene(
    storyboard_doc: dict[str, Any],
    *,
    cinema_project_id: str | None = None,
    cinema_revision: int | None = None,
) -> dict[str, Any]:
    from services import storyboard as sb

    cinema_service, *_rest, CinemaError = _cinema()
    try:
        if cinema_project_id and cinema_revision:
            return cinema_service.create_storyboard_scene(
                storyboard_doc, project_id=cinema_project_id, revision=int(cinema_revision),
            )
        return cinema_service.create_storyboard_scene(storyboard_doc)
    except CinemaError as exc:
        raise sb.StoryboardError(
            "CINEMA_SCENE_FAILED",
            f"Cinema отклонил storyboard-сцену: {exc}",
            details=exc.as_dict() if hasattr(exc, "as_dict") else {"message": str(exc)},
        )


def enqueue_render(
    storyboard_doc: dict[str, Any],
    *,
    profile: str,
    request_id: str,
    cinema_project_id: str | None = None,
    cinema_revision: int | None = None,
    audio: bool = False,
) -> dict[str, Any]:
    from services import storyboard as sb

    cinema_service, *_rest, CinemaError = _cinema()
    scene = ensure_scene(
        storyboard_doc, cinema_project_id=cinema_project_id, cinema_revision=cinema_revision,
    )
    cinema_profile = profile
    try:
        result = cinema_service.render(
            project_id=scene["project_id"],
            revision=int(scene["revision"]),
            profile=cinema_profile,
            device="CPU",
            request_id=request_id,
            audio=bool(audio) if profile != "control" else False,
            max_seconds=None,
        )
    except CinemaError as exc:
        raise sb.StoryboardError(
            "CINEMA_RENDER_FAILED",
            f"Cinema не поставил задание в очередь: {exc}",
            details={
                "cinema_error": exc.as_dict() if hasattr(exc, "as_dict") else {"message": str(exc)},
                "cinema_project_id": scene.get("project_id"),
                "cinema_revision": scene.get("revision"),
            },
        )
    result = dict(result)
    result["cinema_project_id"] = scene["project_id"]
    result["cinema_revision"] = int(scene["revision"])
    result["cinema_revision_hash"] = scene.get("revision_hash")
    result["storyboard_hash"] = storyboard_doc.get("storyboard_hash")
    result["storyboard_sha256"] = scene.get("storyboard_hash")
    return result


def job_status(job_id: str) -> dict[str, Any]:
    from services import storyboard as sb

    cinema_service, *_rest, CinemaError = _cinema()
    try:
        return cinema_service.job_status(job_id)
    except CinemaError as exc:
        raise sb.StoryboardError(
            "CINEMA_JOB_NOT_FOUND",
            f"Cinema не нашёл задание {job_id}: {exc}",
            details=exc.as_dict() if hasattr(exc, "as_dict") else {"message": str(exc)},
        )


def cancel_job(job_id: str) -> dict[str, Any]:
    from services import storyboard as sb

    cinema_service, *_rest, CinemaError = _cinema()
    try:
        return cinema_service.cancel_job(job_id)
    except CinemaError as exc:
        raise sb.StoryboardError(
            "CINEMA_CANCEL_FAILED",
            f"Не удалось отменить задание {job_id}: {exc}",
            details=exc.as_dict() if hasattr(exc, "as_dict") else {"message": str(exc)},
        )


def _jpeg_bytes(path: Path, *, max_dimension: int = 960) -> bytes:
    from PIL import Image

    with Image.open(path) as im:
        im.load()
        img = im.convert("RGB")
        if max(img.size) > max_dimension:
            img.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=88, optimize=True)
        return buf.getvalue()


def publish_preview(
    job_id: str,
    *,
    task_id: str,
    project_id: str,
    revision: int,
    storyboard_hash: str,
    frames: list[int] | None = None,
    include_video: bool = False,
    title: str = "P6.2 storyboard",
    dedup: bool = True,
) -> dict[str, Any]:
    """Публикует <=9 уменьшенных контрольных кадров (+ контактный лист/видео) в артефакты DSM."""
    from services import storyboard as sb

    if not task_id:
        raise sb.StoryboardError("TASK_ID_REQUIRED", "Не передан id текущей задачи для публикации артефактов")
    cinema_service, cinema_config, cinema_jobs, cinema_qa, cinema_storyboard, CinemaError = _cinema()
    try:
        out_dir, manifest = cinema_jobs.resolve_job(job_id)
        out_dir = Path(out_dir).resolve()
        runs_root = (CINEMA_ROOT / "runs").resolve()
        if not out_dir.is_relative_to(runs_root):
            raise sb.StoryboardError("CINEMA_JOB_INVALID", "Каталог задания вне runs/ Cinema")
        spec = cinema_config.spec_from_manifest(manifest)
        if not isinstance(spec.storyboard, dict):
            raise sb.StoryboardError("NOT_STORYBOARD_JOB", "Задание Cinema не относится к orbit_storyboard")
        actual_hash = spec.storyboard_hash
        if actual_hash != storyboard_hash:
            raise sb.StoryboardError(
                "STORYBOARD_HASH_MISMATCH",
                "Задание относится к другой storyboard-версии",
                details={"job_storyboard_hash": actual_hash, "requested": storyboard_hash},
            )
        if spec.storyboard.get("storyboard_hash") != manifest.get("scene", {}).get("storyboard_hash"):
            raise sb.StoryboardError("STORYBOARD_HASH_MISMATCH", "manifest повреждён: storyboard_hash не совпадает")
        allowed = [int(f) for f in (spec.frames or [])]
        selected = sorted({int(f) for f in (frames or []) if int(f) in set(allowed)})
        if not selected:
            selected = cinema_qa.select_review_frames_for_spec(spec, max_frames=9)
        selected = selected[:9]
        if len(selected) > 9:
            raise sb.StoryboardError("TOO_MANY_CONTROL_FRAMES", "Максимум 9 контрольных кадров")
        ranges = cinema_storyboard.frame_ranges(spec.storyboard["shots"], spec.fps)
        def shot_for(frame_no: int) -> str | None:
            for r in ranges:
                if int(r["first_frame"]) <= frame_no <= int(r["last_frame"]):
                    return str(r["shot_id"])
            return None
        db = SessionLocal()
        published: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        try:
            def save(data: bytes, filename: str, kind: str, item_title: str, mime: str,
                     extra: dict[str, Any]) -> None:
                row = artifacts_service.save_file(
                    db,
                    task_id=task_id,
                    filename=filename,
                    data=data,
                    kind=kind,
                    title=item_title,
                    mime=mime,
                    origin="agent:cinema",
                    meta={
                        "job_id": job_id,
                        "project_id": project_id,
                        "revision": revision,
                        "storyboard_hash": storyboard_hash,
                        "cinema_profile": spec.profile,
                        **extra,
                    },
                    dedup=dedup,
                )
                published.append({
                    "artifact_id": row.id,
                    "kind": row.kind,
                    "title": row.title,
                    "mime": row.mime,
                    "size_bytes": row.size_bytes,
                    "content_url": f"/artifacts/{row.id}/content",
                })

            contact = out_dir / "contact-sheet.jpg"
            if contact.is_file() and not contact.is_symlink():
                save(contact.read_bytes(), f"{job_id}-contact-sheet.jpg", "image",
                     f"{title}: контактный лист", "image/jpeg", {"role": "contact_sheet"})

            for frame_no in selected:
                frame_path = out_dir / "frames" / f"{frame_no:04d}.png"
                if not frame_path.is_file() or frame_path.is_symlink():
                    skipped.append({"frame": frame_no, "reason": "missing"})
                    continue
                save(
                    _jpeg_bytes(frame_path), f"{job_id}-frame-{frame_no:04d}.jpg", "image",
                    f"{title}: кадр {frame_no} ({shot_for(frame_no) or '?'})", "image/jpeg",
                    {"role": "control_frame", "frame": frame_no, "shot_id": shot_for(frame_no)},
                )
            video_name = str((manifest.get("artifacts") or {}).get("video") or f"{spec.profile}.mp4")
            video_path = out_dir / video_name
            max_video_bytes = int(float(os.getenv("CINEMA_ARTIFACT_MAX_VIDEO_MB", "64")) * 1024 * 1024)
            if include_video and video_path.is_file() and not video_path.is_symlink():
                vbytes = video_path.stat().st_size
                if vbytes <= max_video_bytes:
                    save(video_path.read_bytes(), f"{job_id}-{video_path.name}", "file",
                         f"{title}: видео ({spec.profile})", "video/mp4", {"role": "video"})
                else:
                    skipped.append({"video": video_name, "reason": "too_large", "bytes": vbytes,
                                    "limit": max_video_bytes})
            elif include_video:
                skipped.append({"video": video_name, "reason": "missing"})
        finally:
            db.close()
        return {
            "ok": True,
            "job_id": job_id,
            "project_id": project_id,
            "revision": int(revision),
            "storyboard_hash": storyboard_hash,
            "job_profile": spec.profile,
            "frames": selected,
            "max_control_frames": 9,
            "artifacts": published,
            "skipped": skipped,
            "hint": "Кадры и видео доступны в правой панели → «Артефакты».",
        }
    except sb.StoryboardError:
        raise
    except CinemaError as exc:
        raise sb.StoryboardError(
            "CINEMA_PUBLISH_FAILED",
            f"Не удалось опубликовать кадры задания {job_id}: {exc}",
            details=exc.as_dict() if hasattr(exc, "as_dict") else {"message": str(exc)},
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("publish_preview failed")
        raise sb.StoryboardError("CINEMA_PUBLISH_FAILED", f"{type(exc).__name__}: {exc}")
