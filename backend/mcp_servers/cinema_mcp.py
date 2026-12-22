"""cinema_mcp.py — P5-мост DSM → Cinema MCP (без сетевых портов и внешних сервисов).

DSM-оркестратор автоматически поднимает файлы из backend/mcp_servers/ как stdio-MCP.
Этот сервер даёт чат-агенту инструменты Cinema (`cinema_*`), вызывает проверенный
сервисный слой `cinema.mcp_service` из соседнего проекта (каталог монтируется в
контейнер) и публикует кадры/видео в артефакты DSM от имени текущего прогона.

Отключение: удалить файл, запись `cinema_director` в config/agent_configs.json и
roles/cinema_director.yaml, затем перезапустить backend/agent_worker (см.
P5-CINEMA-MCP.md). Никаких портов и системных пакетов мост не открывает.
"""

from __future__ import annotations

import io
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

_BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from mcp.server.fastmcp import Context, FastMCP
from PIL import Image

from database import SessionLocal
from services import artifacts as artifacts_service
from services.mcp_meta import caller_role, caller_task_id

CINEMA_ROOT = Path(os.getenv("CINEMA_MCP_ROOT", "/home/ai-line/Projects/cinema-mcp")).resolve()
if str(CINEMA_ROOT) not in sys.path:
    sys.path.insert(0, str(CINEMA_ROOT))

logger = logging.getLogger("contextus.cinema_mcp")

mcp = FastMCP(
    "cinema-mcp",
    instructions=(
        "Cinema MCP (DSM bridge): создание 3D-сцены, черновик/ролик, правка света/камеры, "
        "статус/отмена/продолжение задания и публикация кадров/видео в панель артефактов DSM."
    ),
)

_IMPORT_ERROR: str | None = None
try:
    from cinema import mcp_service as cinema_service  # noqa: E402
    from cinema import jobs as cinema_jobs  # noqa: E402
    from cinema import config as cinema_config  # noqa: E402
    from cinema.errors import CinemaError as CinemaTaskError  # noqa: E402
except Exception as exc:  # noqa: BLE001 — сервер должен подняться и честно сообщить об ошибке
    _IMPORT_ERROR = f"{type(exc).__name__}: {exc}"
    cinema_service = None  # type: ignore[assignment]
    cinema_jobs = None  # type: ignore[assignment]
    cinema_config = None  # type: ignore[assignment]

    class CinemaTaskError(Exception):  # type: ignore[no-redef]
        code = "CINEMA_UNAVAILABLE"
        message = _IMPORT_ERROR

        def as_dict(self) -> dict[str, Any]:
            return {"code": self.code, "message": self.message, "retryable": False}

    logger.exception("Cinema MCP bridge: не удалось импортировать cinema из %s", CINEMA_ROOT)


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=str)


def _err(message: str, code: str = "CINEMA_ERROR") -> str:
    return _json({"ok": False, "error": {"code": code, "message": message}})


def _guard() -> str | None:
    if _IMPORT_ERROR or cinema_service is None:
        return _err(
            f"Cinema MCP недоступен: {_IMPORT_ERROR or 'модуль cinema не импортирован'} "
            f"(CINEMA_MCP_ROOT={CINEMA_ROOT})",
            "CINEMA_UNAVAILABLE",
        )
    return None


def _call(fn_name: str, *args: Any, **kwargs: Any) -> str:
    err = _guard()
    if err:
        return err
    fn = getattr(cinema_service, fn_name)
    try:
        result = fn(*args, **kwargs)
        return _json(result)
    except CinemaTaskError as exc:
        payload = exc.as_dict() if hasattr(exc, "as_dict") else {"code": getattr(exc, "code", "CINEMA_ERROR"), "message": str(exc)}
        return _json({"ok": False, "error": payload})
    except Exception as exc:  # noqa: BLE001
        logger.exception("Cinema tool %s failed", fn_name)
        return _err(f"{type(exc).__name__}: {exc}", "CINEMA_INTERNAL")


# ── Сцена / версии ──────────────────────────────────────────────────

@mcp.tool()
def cinema_list_templates() -> str:
    """Список шаблонов Cinema (orbit): профили (draft/preview/final/benchmark), лимиты distance/sun."""
    return _call("list_templates")


@mcp.tool()
def cinema_create_scene(template: str = "orbit", seed: int = 22, distance: float | None = None, sun: float | None = None) -> str:
    """Создать проект и неизменяемую версию сцены (revision=1). Для orbit: seed=22, distance 0.85–1.30, sun 0.4–1.6."""
    return _call("create_scene", template=template, seed=seed, distance=distance, sun=sun)


@mcp.tool()
def cinema_get_scene(project_id: str, revision: int | None = None) -> str:
    """Получить сцену/версию (без revision — последнюю) и историю версий."""
    return _call("get_scene", project_id, revision)


@mcp.tool()
def cinema_revise_scene(project_id: str, revision: int, patch: dict[str, float]) -> str:
    """Создать новую неизменяемую версию сцены: patch {"sun": 1.1} или {"distance": 1.15}."""
    return _call("revise_scene", project_id, revision, patch)


# ── Рендер / очередь ───────────────────────────────────────────────

@mcp.tool()
def cinema_render(
    project_id: str,
    revision: int,
    profile: str = "draft",
    device: str = "CPU",
    request_id: str | None = None,
    audio: bool = False,
    max_seconds: float | None = None,
) -> str:
    """Поставить рендер в очередь Cinema и сразу вернуть job_id.

    profile: benchmark (9 кадров, без MP4), draft (640×360, 90 кадров, ~25 с, MP4), preview/final (дольше).
    audio=true добавляет собственный синтезированный AAC stereo 48 кГц (для draft/preview/final).
    """
    return _call(
        "render", project_id=project_id, revision=revision, profile=profile, device=device,
        request_id=request_id, audio=audio, max_seconds=max_seconds,
    )


@mcp.tool()
def cinema_job_status(job_id: str) -> str:
    """Статус задания Cinema: state, phase, frames_verified, video/audio, error, timings."""
    return _call("job_status", job_id)


@mcp.tool()
def cinema_wait_job(job_id: str, timeout_seconds: int = 120, poll_seconds: float = 0.5) -> str:
    """Дождаться завершения задания (до timeout_seconds, максимум 300) и вернуть статус.

    Черновик draft обычно занимает ~25 с; для долгих заданий возвращает timed_out=true и текущий статус.
    """
    err = _guard()
    if err:
        return err
    timeout = max(1, min(int(timeout_seconds), 300))
    poll = max(0.2, min(float(poll_seconds), 2.0))
    deadline = time.monotonic() + timeout
    last: dict[str, Any] | None = None
    while True:
        try:
            last = cinema_service.job_status(job_id)
        except CinemaTaskError as exc:
            payload = exc.as_dict() if hasattr(exc, "as_dict") else {"code": getattr(exc, "code", "CINEMA_ERROR"), "message": str(exc)}
            return _json({"ok": False, "error": payload})
        except Exception as exc:  # noqa: BLE001
            logger.exception("cinema_wait_job failed")
            return _err(f"{type(exc).__name__}: {exc}", "CINEMA_INTERNAL")
        state = (last or {}).get("state")
        if state in ("succeeded", "failed", "cancelled", "interrupted"):
            return _json({"ok": True, "timed_out": False, **last})
        if time.monotonic() >= deadline:
            return _json({"ok": True, "timed_out": True, **last})
        time.sleep(poll)


@mcp.tool()
def cinema_cancel_job(job_id: str) -> str:
    """Отменить задание Cinema (queued → cancelled; running → cancel_requested, worker остановит Blender/FFmpeg)."""
    return _call("cancel_job", job_id)


@mcp.tool()
def cinema_resume_job(job_id: str) -> str:
    """Продолжить прерванное/отменённое/упавшее задание с тем же job_id (дорисовывает недостающие кадры)."""
    return _call("resume_job", job_id)


@mcp.tool()
def cinema_list_jobs(limit: int = 20, offset: int = 0, project_id: str | None = None, state: str | None = None) -> str:
    """Список заданий Cinema (свежие первыми), с фильтром по проекту/состоянию."""
    return _call("list_jobs", limit=limit, offset=offset, project_id=project_id, state=state)


@mcp.tool()
def cinema_list_artifacts(job_id: str) -> str:
    """Артефакты задания Cinema (video, audio.wav, .blend, contact-sheet, кадры, логи) и их sha256."""
    return _call("list_artifacts", job_id)


@mcp.tool()
def cinema_encode(job_id: str) -> str:
    """Пересобрать MP4 из готовых PNG без Blender (при audio=true заново синтезирует audio.wav)."""
    return _call("encode_job", job_id)


@mcp.tool()
def cinema_qa_report(job_id: str, manual_review: dict[str, Any] | None = None, vision_report: dict[str, Any] | None = None) -> str:
    """Контроль качества задания Cinema: целостность PNG/MP4/звука, экспозиция, склейки, список дефектов."""
    return _call("qa_report", job_id, manual_review=manual_review, vision_report=vision_report)


# ── Публикация кадров/видео в артефакты DSM ────────────────────────

def _safe_output_dir(job_id: str) -> tuple[Path, dict[str, Any]]:
    out_dir, manifest = cinema_jobs.resolve_job(job_id)
    out_dir = Path(out_dir).resolve()
    runs_root = (CINEMA_ROOT / "runs").resolve()
    if not out_dir.is_relative_to(runs_root):
        raise ValueError(f"output_dir вне runs/ Cinema: {out_dir}")
    return out_dir, manifest


def _jpeg_bytes(path: Path, *, max_dimension: int = 960) -> bytes:
    with Image.open(path) as im:
        im.load()
        img = im.convert("RGB")
        if max(img.size) > max_dimension:
            img.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=88, optimize=True)
        return buf.getvalue()


def _choose_frames(manifest: dict[str, Any]) -> list[int]:
    scene = manifest.get("scene") or {}
    frames = [int(f) for f in (scene.get("frames") or [])]
    if not frames:
        return []
    if len(frames) <= 3:
        return frames
    return [frames[0], frames[len(frames) // 2], frames[-1]]


@mcp.tool()
def cinema_publish_preview(
    ctx: Context,
    job_id: str,
    title: str = "Черновик",
    frames: str = "",
    include_video: bool = True,
) -> str:
    """Опубликовать в панели «Артефакты» DSM контактный лист, кадры и MP4 задания Cinema.

    frames — необязательный список номеров через запятую (не более 6); по умолчанию первый/средний/последний кадр.
    Видео публикуется как файл для скачивания/открытия, кадры — как изображения.
    """
    err = _guard()
    if err:
        return err
    task_id = caller_task_id(ctx)
    if not task_id:
        return _err("не передан id прогона (contextus/task_id) — публикация кадров отменена", "TASK_ID_REQUIRED")
    try:
        out_dir, manifest = _safe_output_dir(job_id)
    except Exception as exc:  # noqa: BLE001
        return _err(f"{type(exc).__name__}: {exc}", "CINEMA_JOB_NOT_FOUND")

    try:
        job_info = cinema_service.job_status(job_id) or {}
    except Exception:  # noqa: BLE001 — manifest уже проверен, публикация не должна падать из-за метаданных
        job_info = {}

    profile = str(manifest.get("profile") or "")
    state = str(manifest.get("state") or "")
    selected: list[int] = []
    if frames.strip():
        for part in frames.replace(";", ",").split(","):
            part = part.strip()
            if part.isdigit():
                selected.append(int(part))
        selected = selected[:6]
    if not selected:
        selected = _choose_frames(manifest)

    published: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    max_video_bytes = int(float(os.getenv("CINEMA_ARTIFACT_MAX_VIDEO_MB", "64")) * 1024 * 1024)
    db = SessionLocal()
    try:
        def save(data: bytes, filename: str, kind: str, item_title: str, mime: str, extra: dict[str, Any]) -> None:
            row = artifacts_service.save_file(
                db,
                task_id=task_id,
                filename=filename,
                data=data,
                kind=kind,
                title=item_title,
                mime=mime,
                origin="agent:cinema",
                meta={"job_id": job_id, "profile": profile, **extra},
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
            if frame_path.is_file() and not frame_path.is_symlink():
                save(_jpeg_bytes(frame_path), f"{job_id}-frame-{frame_no:04d}.jpg", "image",
                     f"{title}: кадр {frame_no}", "image/jpeg", {"role": "frame", "frame": frame_no})
            else:
                skipped.append({"frame": frame_no, "reason": "missing"})

        video_name = str((manifest.get("artifacts") or {}).get("video") or f"{profile}.mp4")
        video_path = out_dir / video_name
        if include_video and video_path.is_file() and not video_path.is_symlink():
            vbytes = video_path.stat().st_size
            if vbytes <= max_video_bytes:
                save(video_path.read_bytes(), f"{job_id}-{video_path.name}", "file",
                     f"{title}: видео ({profile})", "video/mp4", {"role": "video"})
            else:
                skipped.append({"video": video_name, "reason": "too_large", "bytes": vbytes, "limit": max_video_bytes})
        elif include_video:
            skipped.append({"video": video_name, "reason": "missing"})
    except ValueError as exc:
        return _err(str(exc), "ARTIFACT_REJECTED")
    except Exception as exc:  # noqa: BLE001
        logger.exception("cinema_publish_preview failed")
        return _err(f"{type(exc).__name__}: {exc}", "CINEMA_PUBLISH_FAILED")
    finally:
        db.close()

    video_meta = manifest.get("video") or {}
    return _json({
        "ok": True,
        "job_id": job_id,
        "task_id": task_id,
        "role": caller_role(ctx) or None,
        "project_id": job_info.get("project_id") or manifest.get("project_id") or None,
        "scene_id": job_info.get("scene_id") or None,
        "revision": job_info.get("revision"),
        "profile": profile,
        "state": state,
        "video": {
            "file": video_name,
            "width": video_meta.get("width"),
            "height": video_meta.get("height"),
            "fps": video_meta.get("fps"),
            "frames": video_meta.get("frames"),
            "duration_s": video_meta.get("duration_s"),
            "audio": video_meta.get("audio"),
        },
        "artifacts": published,
        "skipped": skipped,
        "hint": "Кадры и видео доступны в правой панели → «Артефакты».",
    })


if __name__ == "__main__":
    mcp.run()
