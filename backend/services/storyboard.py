"""
services/storyboard.py — P6.3: творческая раскадровка Cinema в DSM.

Контракт: `cinema/storyboard/v1` (JSON Schema в backend/storyboard/v1/schema.json).
P6.1: capabilities, brief/версии/согласования, валидация, команда и план.
P6.2: control/draft/preview через существующую очередь Cinema.
P6.3: полный творческий цикл в чате и отдельное явное разрешение пользователя
на final конкретной revision/черновика (без автоматического final).
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import re
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from database import SessionLocal
from models import (
    AgentSubtask,
    AgentTask,
    CinemaStoryboardApproval,
    CinemaStoryboardContribution,
    CinemaStoryboardFinalApproval,
    CinemaStoryboardProject,
    CinemaStoryboardPreview,
    CinemaStoryboardQualityCheck,
    CinemaStoryboardRenderJob,
    CinemaStoryboardUserPolicy,
    CinemaStoryboardVariant,
    CinemaStoryboardVariantSet,
    CinemaStoryboardRevision,
    CinemaStoryboardUsage,
    ExecutionTrace,
)
from services import storyboard_quality as quality

logger = logging.getLogger("contextus.storyboard")

SCHEMA_VERSION = "cinema/storyboard/v1"
SCHEMA_PATH = (
    Path(__file__).resolve().parent.parent / "storyboard" / "v1" / "schema.json"
)
EXAMPLE_PATH = SCHEMA_PATH.with_name("example.json")

COORDINATOR_ROLE = "cinema_creative_director"
SPECIALIST_ROLES = (
    "cinema_writer",
    "cinema_cinematographer",
    "cinema_art_director",
    "cinema_editor_sound",
)
CREATIVE_ROLES = (COORDINATOR_ROLE,) + SPECIALIST_ROLES

MAX_BASE_PER_SPECIALIST = 1
MAX_EXTRA_TOTAL = 2

PROJECT_STATUSES = (
    "brief",
    "planning",
    "awaiting_approval",
    "approved",
    "rendering",
    "review",
    "completed",
    "failed",
    "cancelled",
)
VALID_TRANSITIONS: dict[str, set[str]] = {
    "brief": {"planning", "cancelled", "failed"},
    "planning": {"awaiting_approval", "cancelled", "failed"},
    "awaiting_approval": {"approved", "cancelled", "failed"},
    "approved": {"rendering", "awaiting_approval", "cancelled", "failed"},
    "rendering": {"review", "completed", "failed", "cancelled", "awaiting_approval"},
    "review": {"rendering", "completed", "failed", "cancelled", "awaiting_approval"},
    "completed": set(),
    "failed": set(),
    "cancelled": set(),
}

STORYBOARD_TOOLS = (
    "cinema_storyboard_capabilities",
    "cinema_storyboard_start",
    "cinema_storyboard_get",
    "cinema_storyboard_save_revision",
    "cinema_storyboard_revise_shot",
    "cinema_storyboard_approve",
    "cinema_storyboard_approve_final",
    "cinema_storyboard_cancel",
    "cinema_storyboard_publish_plan",
    "cinema_storyboard_enqueue_render",
    "cinema_storyboard_publish_preview",
)
PUBLISH_PLAN_TOOL = "cinema_storyboard_publish_plan"

#: поля, которые координатор/специалист может передать в input-контракт shot
_SHOT_INPUT_REQUIRED = (
    "shot_id",
    "purpose",
    "duration_ms",
    "shot_size",
    "camera",
    "lighting",
    "transition",
)
_SHOT_INPUT_ALLOWED = set(_SHOT_INPUT_REQUIRED)
_POSE_FIELDS = ("radius_u", "azimuth_deg", "elevation_deg", "fov_deg")
PROJECT_MENTION_RE = re.compile(r"\bsbp_[a-z0-9]{6,24}\b", re.IGNORECASE)

#: Узкий документированный формат явной команды согласования первого выпуска.
#: Команда должна быть ВСЕМ сообщением пользователя, а не фрагментом цитаты,
#: вопроса, условия или обещания.
APPROVAL_FORMAT_HINT = "Одобряю версию N [проекта sbp_...]"
FINAL_APPROVAL_FORMAT_HINT = "Разрешаю финальный рендер версии N [проекта sbp_...]"
CANCEL_FORMAT_HINT = "Отмени проект [sbp_...]"
_FINAL_APPROVAL_COMMAND_RE = re.compile(
    r"^\s*(?:(?:да|пожалуйста)\s*[,!.]?\s*)?"
    r"(?P<verb>разрешаю|одобряю|подтверждаю|утверждаю|approve)"
    r"\s+(?:запуск\s+)?(?:финальн(?:ый|ого|ом)?\s+(?:рендер|ролик|видео)|final\s+(?:render|video))"
    r"\s+(?:верси(?:я|ю|и|ей)|version|rev(?:ision)?|v)\s*№?\s*(?P<revision>\d+)"
    r"(?:\s+(?:(?:проекта|проект|project)\s+)?(?P<project>sbp_[a-z0-9]{6,24}))?"
    r"(?:\s*,?\s*пожалуйста)?"
    r"\s*[.!]*\s*$",
    re.IGNORECASE,
)
_APPROVAL_COMMAND_RE = re.compile(
    r"^\s*(?:(?:да|пожалуйста)\s*[,!.]?\s*)?"
    r"(?P<verb>одобряю|утверждаю|подтверждаю|принимаю|approve|согласен|согласна)"
    r"(?:\s+(?:с\s+)?(?:верси(?:я|ю|и|ей)|version|rev(?:ision)?|v)\s*№?\s*(?P<revision>\d+))?"
    r"(?:\s+(?:(?:проекта|проект|project)\s+)?(?P<project>sbp_[a-z0-9]{6,24}))?"
    r"(?:\s*,?\s*пожалуйста)?"
    r"\s*[.!]*\s*$",
    re.IGNORECASE,
)
_CANCEL_COMMAND_RE = re.compile(
    r"^\s*(?:(?:да|пожалуйста)\s*[,!.]?\s*)?"
    r"(?P<verb>отмени|отменить|останови|остановить|cancel)"
    r"(?:\s+(?:(?:этот|текущий)\s+)?(?:проект|работу|раскадровку|project))?"
    r"(?:\s+(?:(?:проект|project)\s+)?(?P<project>sbp_[a-z0-9]{6,24}))?"
    r"(?:\s*,?\s*пожалуйста)?"
    r"\s*[.!]*\s*$",
    re.IGNORECASE,
)
_QUOTE_CHARS = "«»\"“”„‟'`"
_CONDITIONAL_RE = re.compile(
    r"(?<!\w)(?:если|когда)(?!\w)|при\s+условии|в\s+случае", re.IGNORECASE
)
_NEGATION_RE = re.compile(
    r"(?<!\w)(?:не\s+(?:одобряю|утверждаю|подтверждаю|принимаю|согласен|согласна|"
    r"отменяй|отменить|отменять|останавливай|останавливать|надо\s+отменять)|"
    r"отклоняю|отказываюсь|против|do\s+not\s+(?:approve|cancel)|don't\s+(?:approve|cancel))",
    re.IGNORECASE,
)


def _has_quoted_fragment(text: str) -> bool:
    return any(ch in text for ch in _QUOTE_CHARS)


def _parse_approval_command(text: str) -> tuple[dict[str, Any] | None, str | None]:
    raw = str(text or "").strip()
    if not raw:
        return None, "empty"
    if _has_quoted_fragment(raw):
        return None, "quoted_text"
    if "?" in raw:
        return None, "question"
    if _CONDITIONAL_RE.search(raw):
        return None, "conditional"
    if _NEGATION_RE.search(raw):
        return None, "negation"
    match = _APPROVAL_COMMAND_RE.fullmatch(raw)
    if not match:
        return None, "not_explicit_single_command"
    return {
        "verb": match.group("verb").lower(),
        "revision": int(match.group("revision")) if match.group("revision") else None,
        "project_id": (match.group("project") or "").lower() or None,
    }, None


def _parse_final_approval_command(text: str) -> tuple[dict[str, Any] | None, str | None]:
    raw = str(text or "").strip()
    if not raw:
        return None, "empty"
    if _has_quoted_fragment(raw):
        return None, "quoted_text"
    if "?" in raw:
        return None, "question"
    if _CONDITIONAL_RE.search(raw):
        return None, "conditional"
    if _NEGATION_RE.search(raw):
        return None, "negation"
    match = _FINAL_APPROVAL_COMMAND_RE.fullmatch(raw)
    if not match:
        return None, "not_explicit_final_command"
    return {
        "verb": match.group("verb").lower(),
        "revision": int(match.group("revision")),
        "project_id": (match.group("project") or "").lower() or None,
    }, None


def _parse_cancel_command(text: str) -> tuple[dict[str, Any] | None, str | None]:
    raw = str(text or "").strip()
    if not raw:
        return None, "empty"
    if _has_quoted_fragment(raw):
        return None, "quoted_text"
    if "?" in raw:
        return None, "question"
    if _CONDITIONAL_RE.search(raw):
        return None, "conditional"
    if _NEGATION_RE.search(raw):
        return None, "negation"
    match = _CANCEL_COMMAND_RE.fullmatch(raw)
    if not match:
        return None, "not_explicit_single_command"
    return {
        "verb": match.group("verb").lower(),
        "project_id": (match.group("project") or "").lower() or None,
    }, None


def _bound_user_text(
    db,
    task_id: str | None,
    user_text: str | None,
    *,
    error_code: str,
    expected_format: str,
) -> tuple[str, Any]:
    """Получить реальный текст текущей задачи; user_text не может его подменить."""
    if not task_id:
        raise StoryboardError(
            error_code,
            "Нужен контекст текущей пользовательской задачи; без него намерение не доказано",
            details={
                "reason": "task_context_missing",
                "clarification_required": True,
                "expected_format": expected_format,
            },
        )
    task = db.query(AgentTask).filter(AgentTask.id == str(task_id)).first()
    if task is None:
        raise StoryboardError(
            error_code,
            "Текущая пользовательская задача не найдена; намерение не доказано",
            details={
                "reason": "task_not_found",
                "task_id": str(task_id),
                "clarification_required": True,
                "expected_format": expected_format,
            },
        )
    query = str(task.query or "").strip()
    if not query:
        raise StoryboardError(
            error_code,
            "В текущей пользовательской задаче нет текста сообщения; намерение не доказано",
            details={
                "reason": "empty_task_query",
                "task_id": str(task_id),
                "clarification_required": True,
                "expected_format": expected_format,
            },
        )
    if user_text is not None and str(user_text).strip() != query:
        raise StoryboardError(
            "TASK_CONTEXT_MISMATCH",
            "Переданный user_text не совпадает с текущим сообщением пользовательской задачи",
            details={
                "reason": "user_text_mismatch",
                "task_id": str(task_id),
                "expected_format": expected_format,
            },
        )
    return query, task


class StoryboardError(Exception):
    """Структурированная ошибка контракта/состояния P6.1."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: Any | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
        self.retryable = retryable

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": {
                "code": self.code,
                "message": self.message,
                "details": self.details,
                "retryable": self.retryable,
            },
        }


# ── Схема и capabilities ───────────────────────────────────────────

@lru_cache(maxsize=1)
def load_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _non_finite(value: Any, path: str = "$") -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    if isinstance(value, float):
        if not math.isfinite(value):
            errors.append(
                {"code": "NON_FINITE_NUMBER", "path": path, "message": "NaN/Infinity запрещены"}
            )
    elif isinstance(value, dict):
        for k, v in value.items():
            errors.extend(_non_finite(v, f"{path}.{k}"))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            errors.extend(_non_finite(v, f"{path}[{i}]"))
    return errors


def _jsonschema_errors(instance: Any, schema: dict[str, Any]) -> list[dict[str, Any]]:
    validator = Draft202012Validator(schema)
    out: list[dict[str, Any]] = []
    for err in sorted(validator.iter_errors(instance), key=lambda e: list(e.absolute_path)):
        path = "$"
        for part in err.absolute_path:
            if isinstance(part, int):
                path += f"[{part}]"
            else:
                path += f".{part}"
        out.append(
            {
                "code": "SCHEMA_VALIDATION_ERROR",
                "path": path,
                "validator": str(err.validator),
                "message": err.message,
            }
        )
    return out


def _input_schema() -> dict[str, Any]:
    full = load_schema()
    shot_def = full["$defs"]["shot"]
    shot_props = {
        k: v for k, v in shot_def["properties"].items() if k not in ("start_ms", "end_ms")
    }
    shot_req = [k for k in shot_def["required"] if k not in ("start_ms", "end_ms")]
    defs = dict(full["$defs"])
    defs["shot_input"] = {
        "type": "object",
        "additionalProperties": False,
        "required": shot_req,
        "properties": shot_props,
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "required": ["logline", "visual_intent", "shots", "audio", "unresolved_constraints"],
        "properties": {
            "logline": full["properties"]["logline"],
            "visual_intent": full["properties"]["visual_intent"],
            "shots": {
                "type": "array",
                "minItems": 3,
                "maxItems": 5,
                "items": {"$ref": "#/$defs/shot_input"},
            },
            "audio": {"$ref": "#/$defs/audio"},
            "unresolved_constraints": {
                "type": "array",
                "items": {"$ref": "#/$defs/constraint"},
            },
        },
        "$defs": defs,
    }


def capabilities() -> dict[str, Any]:
    """Машинно-читаемый источник истины для команды и валидатора (P6.3)."""
    full = load_schema()
    return {
        "schema_version": SCHEMA_VERSION,
        "phase": "P6.3",
        "contract": {
            "status": "available",
            "schema_path": "backend/storyboard/v1/schema.json",
            "example_path": "backend/storyboard/v1/example.json",
            "json_schema_id": full.get("$id"),
        },
        "render": {
            "available": True,
            "phase": "P6.3",
            "template": "orbit_storyboard",
            "template_version": "1.0",
            "profiles": {
                "control": {"max_frames": 9, "video": False, "audio": False},
                "draft": {"max_frames": None, "video": True},
                "preview": {"max_frames": None, "video": True},
                "final": {"max_frames": None, "video": True},
            },
            "final": {
                "available": True,
                "requires_separate_approval": True,
                "requires_successful_draft": True,
                "approval_tool": "cinema_storyboard_approve_final",
                "approval_format": FINAL_APPROVAL_FORMAT_HINT,
                "note": "final — только после отдельного явного разрешения пользователя на конкретную revision/hash и показанный успешный draft/preview",
                "estimated_time_note": "полный final на CPU ориентировочно ~12–15 мин (360 кадров 1920×1080, 24 fps); точная оценка зависит от машины",
            },
            "max_control_frames": 9,
            "audio": "preset orbit_ambient_v1, акценты по фактическим склейкам storyboard",
            "note": (
                "P6.3: control (<=9 кадров без MP4), draft и preview проходят через существующую очередь Cinema; "
                "final запускается только после отдельного явного разрешения пользователя на конкретную revision."
            ),
        },
        "tools": {
            "available": list(STORYBOARD_TOOLS),
            "render_enqueue": {
                "tool": "cinema_storyboard_enqueue_render",
                "status": "available",
                "phase": "P6.2/P6.3",
                "note": "control/draft/preview после согласования; final — только при действующем отдельном final-разрешении пользователя",
            },
            "final_approval": {
                "tool": "cinema_storyboard_approve_final",
                "status": "available",
                "phase": "P6.3",
                "format": FINAL_APPROVAL_FORMAT_HINT,
            },
        },
        "templates": [
            {
                "id": "orbit",
                "version": "1.0",
                "available_for_storyboard": False,
                "status": "technical_p5_only",
                "note": "существующий orbit (distance/sun) сохранён без изменений; не используется как storyboard-рендер",
            },
            {
                "id": "orbit_storyboard",
                "version": "1.0",
                "available_for_storyboard": True,
                "status": "available",
                "phase": "P6.2/P6.3",
                "note": "управляемые планы: камера/свет/склейки/звук по cinema/storyboard/v1; код сцены вне seed/",
            },
        ],
        "duration_ms": {"const": 15000},
        "aspect_ratio": {"const": "16:9"},
        "shots": {
            "min": 3,
            "max": 5,
            "duration_step_ms": 500,
            "duration_min_ms": 1500,
            "duration_max_ms": 9000,
            "sum_ms": 15000,
            "interval": "полуоткрытые [start_ms,end_ms) в секундах; start_ms/end_ms вычисляет сервер",
        },
        "camera": {
            "render_status": "available",
            "coordinate_system": (
                "правая система координат сцены; цель (target) в начале координат; камера "
                "задаётся сферическими координатами вокруг цели: radius_u — расстояние в "
                "условных орбитальных единицах сцены (u); azimuth_deg — азимут в градусах "
                "[-180,180], 0 — фронт, положительное направление — по часовой стрелке при "
                "взгляде сверху; elevation_deg — угол над экваториальной плоскостью [-60,60]; "
                "fov_deg — вертикальный угол обзора [25,70]"
            ),
            "presets": {
                "static": {
                    "status": "available",
                    "description": "неподвижный план: start == end по всем параметрам",
                },
                "dolly": {
                    "status": "available",
                    "description": (
                        "радиальное приближение/удаление вокруг цели: |radius_u_end - "
                        "radius_u_start| >= 0.25 и относительное изменение радиуса >= 20% "
                        "(жёсткий гейт качества); azimuth_deg/elevation_deg/fov_deg не меняются"
                    ),
                },
                "arc": {
                    "status": "available",
                    "description": (
                        "дуговой облёт вокруг цели: 20 <= |azimuth_deg_end - azimuth_deg_start| "
                        "<= 180; radius_u/elevation_deg/fov_deg не меняются"
                    ),
                },
            },
            "params": {
                "radius_u": {"type": "number", "unit": "orbit units (u)", "min": 2.0, "max": 12.0},
                "azimuth_deg": {"type": "number", "unit": "degrees", "min": -180.0, "max": 180.0},
                "elevation_deg": {"type": "number", "unit": "degrees", "min": -60.0, "max": 60.0},
                "fov_deg": {"type": "number", "unit": "degrees", "min": 25.0, "max": 70.0},
            },
            "targets": ["satellite_detail", "satellite_core", "earth_limb"],
            "easings": ["linear", "smoothstep"],
        },
        "lighting": {
            "render_status": "available",
            "params": {
                "key_intensity": {"type": "number", "unit": "relative", "min": 0.4, "max": 1.6},
                "key_direction_deg": {"type": "number", "unit": "degrees azimuth", "min": 0.0, "max": 360.0},
            },
            "note": "материалы/цвет/текстуры не являются параметрами пилота; не обещать их изменение",
        },
        "editing": {
            "render_status": "available",
            "transitions": ["cut"],
            "note": "в пилоте только жёсткая склейка; акценты звука выводятся из границ планов",
        },
        "audio": {
            "render_status": "available",
            "presets": {
                "orbit_ambient_v1": {
                    "status": "available",
                    "description": "единственный локальный пресет пилота; акценты по фактическим склейкам",
                }
            },
            "seed": {"type": "integer", "min": 0, "max": 2147483647},
            "fade_in_ms": {"type": "integer", "min": 0, "max": 1000},
            "fade_out_ms": {"type": "integer", "min": 0, "max": 2000},
        },
        "profiles": {
            "draft": {"fps": 6, "frames": 90},
            "preview": {"fps": 12, "frames": 180},
            "final": {"fps": 24, "frames": 360},
            "note": "профили P5 сохранены; storyboard-исполнение доступно с P6.2; final — только после отдельного разрешения",
        },
        "frame_mapping": {
            "fps": [6, 12, 24],
            "formula": "frame = floor(t_ms * fps / 1000) + 1 (1-indexed); план — [start_ms,end_ms)",
            "boundary_example": {
                "t_ms": 5000,
                "next_shot_first_frame": {"draft_6fps": 31, "preview_12fps": 61, "final_24fps": 121},
            },
            "totals": {"draft": 90, "preview": 180, "final": 360},
        },
        "approval": {
            "requires_real_task_context": True,
            "requires_explicit_single_command": True,
            "approval_format": APPROVAL_FORMAT_HINT,
            "final_approval_format": FINAL_APPROVAL_FORMAT_HINT,
            "final_approval_tool": "cinema_storyboard_approve_final",
            "final_requires_shown_draft": True,
            "cancel_format": CANCEL_FORMAT_HINT,
            "rejected_as_not_command": [
                "цитаты и пересказ документов/сообщений",
                "вопросы и предположения",
                "условия, обещания и несколько фраз/команд в одном сообщении",
                "отрицания",
            ],
            "on_ambiguous_or_noncommand": (
                "состояние не меняется; возвращается USER_APPROVAL_REQUIRED / "
                "USER_CANCEL_REQUIRED / APPROVAL_AMBIGUOUS / CANCEL_AMBIGUOUS, "
                "координатор просит пользователя уточнить"
            ),
            "binding": "project_id + revision + storyboard_hash + реальный AgentTask текущего сообщения",
        },
        "team": {
            "coordinator": COORDINATOR_ROLE,
            "specialists": list(SPECIALIST_ROLES),
            "budget": {
                "base_calls_per_specialist": MAX_BASE_PER_SPECIALIST,
                "extra_calls_total": MAX_EXTRA_TOTAL,
            },
            "parallel": False,
            "note": "специалисты не делегируют и не запускают рендер; координатор — единственный делегирующий",
        },
        "quality": {
            "technical_qa": "техническая QA Cinema (integrity/ожидаемые склейки/яркость/аудио); не равна художественной приёмке пользователя",
            "hard_gates": {
                "min_dolly_relative_change": quality.MIN_DOLLY_RELATIVE_CHANGE,
                "min_arc_change_deg": quality.MIN_ARC_CHANGE_DEG,
                "min_key_intensity": quality.MIN_KEY_INTENSITY,
                "forbid_adjacent_same_motion": True,
                "min_dynamic_shots": "не меньше 2 и не меньше N-1 (не более одного статичного плана)",
                "qa_mean_luma_min": quality.DEFAULT_QA_MEAN_LUMA_MIN,
                "version_comparison": (
                    "блокируются только нарушения порогов; снижение движения/света "
                    "в пределах порогов допустимо (включая явные просьбы «спокойнее/темнее») "
                    "и показывается как metric_changes для сравнения версий"
                ),
                "note": "гейты выполняются кодом без LLM; ошибка возвращается как отказ с номером круга",
            },
            "max_rework_rounds": quality.MAX_REWORK_ROUNDS,
            "max_auto_corrections_per_cycle": 2,
            "auto_corrections_note": (
                "при отказе гейта агент обязан переделать план и повторить вызов; "
                "после исчерпания кругов — честно показать ошибки пользователю, не публиковать план и не запускать рендер"
            ),
            "qa_gate_note": (
                "черновик с тёмными кадрами/нарушением целостности не отдаётся как готовый: "
                "ready=false, final-предложение не создаётся, final запрещён"
            ),
            "artistic_acceptance": "user",
        },
        "limitations": [
            "P6.3: доступны control (<=9 кадров без MP4), draft и preview; final — только после отдельного явного разрешения пользователя на конкретную revision/hash и показанный draft",
            "новые объекты, персонажи, речь, внешние ассеты, платные сервисы, соцсети и GPU не входят в пилот",
            "изменение материала/цвета/текстуры объекта не поддержано: параметра нет — доступны свет, камера, крупность, ритм",
            "правка плана создаёт новую revision и полный повторный рендер draft; оптимизация только изменённых кадров — отдельная работа",
            "согласование и final-разрешение не подменяются ассистентом: нужны реальный AgentTask и явная команда пользователя",
        ],
        "unsupported_examples": [
            {
                "request": "поменять цвет/материал корпуса спутника",
                "response": "параметр материала/цвета не реализован; доступны сила/направление ключевого света и камера",
            },
            {
                "request": "запустить финальный рендер сейчас",
                "response": "без отдельного явного разрешения пользователя на конкретную revision/hash и показанный draft final не запускается; доступны draft/preview",
            },
        ],
    }


# ── Валидация контракта ───────────────────────────────────────────

def _pose_equal(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return all(float(a[k]) == float(b[k]) for k in _POSE_FIELDS)


def _camera_semantic_errors(shot: dict[str, Any], path: str) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    cam = shot.get("camera") or {}
    preset = cam.get("preset")
    start, end = cam.get("start") or {}, cam.get("end") or {}
    if not all(k in start for k in _POSE_FIELDS) or not all(k in end for k in _POSE_FIELDS):
        return errors  # schema-ошибка уже есть
    try:
        if preset == "static":
            if not _pose_equal(start, end):
                errors.append({
                    "code": "STATIC_CAMERA_MUST_NOT_MOVE",
                    "path": f"{path}.camera",
                    "message": "static-план требует start == end по radius_u/azimuth_deg/elevation_deg/fov_deg",
                })
        elif preset == "dolly":
            if abs(float(end["radius_u"]) - float(start["radius_u"])) < 0.25 - 1e-9:
                errors.append({
                    "code": "DOLLY_RADIUS_MUST_CHANGE",
                    "path": f"{path}.camera",
                    "message": "dolly требует |radius_u_end - radius_u_start| >= 0.25",
                })
            for key in ("azimuth_deg", "elevation_deg", "fov_deg"):
                if float(end[key]) != float(start[key]):
                    errors.append({
                        "code": "DOLLY_MUST_BE_RADIAL",
                        "path": f"{path}.camera.end.{key}",
                        "message": f"dolly: {key} должен совпадать в start и end (радиальное движение)",
                    })
        elif preset == "arc":
            delta = abs(float(end["azimuth_deg"]) - float(start["azimuth_deg"]))
            if not (20.0 <= delta <= 180.0):
                errors.append({
                    "code": "ARC_AZIMUTH_OUT_OF_RANGE",
                    "path": f"{path}.camera",
                    "message": "arc требует 20 <= |azimuth_end - azimuth_start| <= 180",
                })
            for key in ("radius_u", "elevation_deg", "fov_deg"):
                if float(end[key]) != float(start[key]):
                    errors.append({
                        "code": "ARC_MUST_KEEP_AXIS",
                        "path": f"{path}.camera.end.{key}",
                        "message": f"arc: {key} должен совпадать в start и end (облёт вокруг цели)",
                    })
    except (TypeError, ValueError, KeyError):
        # нечисловые значения уже отсечёт JSON Schema
        pass
    return errors


def _semantic_errors(shots: list[dict[str, Any]], *, require_timeline: bool = False) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    if not isinstance(shots, list):
        return [{"code": "SHOTS_NOT_ARRAY", "path": "$.shots", "message": "shots должен быть массивом"}]
    if not (3 <= len(shots) <= 5):
        errors.append({
            "code": "SHOT_COUNT_INVALID",
            "path": "$.shots",
            "message": "в раскадровке должно быть от 3 до 5 планов",
        })
    seen: set[str] = set()
    total = 0
    cursor = 0
    for i, shot in enumerate(shots):
        if not isinstance(shot, dict):
            errors.append({"code": "SHOT_NOT_OBJECT", "path": f"$.shots[{i}]", "message": "shot должен быть объектом"})
            continue
        path = f"$.shots[{i}]"
        sid = shot.get("shot_id")
        if isinstance(sid, str):
            if sid in seen:
                errors.append({
                    "code": "DUPLICATE_SHOT_ID",
                    "path": f"{path}.shot_id",
                    "message": f"shot_id '{sid}' повторяется",
                })
            seen.add(sid)
        dur = shot.get("duration_ms")
        if isinstance(dur, bool) or not isinstance(dur, int):
            errors.append({"code": "DURATION_NOT_INTEGER", "path": f"{path}.duration_ms", "message": "duration_ms должен быть целым числом"})
        else:
            if dur <= 0:
                errors.append({"code": "DURATION_MUST_BE_POSITIVE", "path": f"{path}.duration_ms", "message": "duration_ms должен быть > 0"})
            if dur % 500 != 0:
                errors.append({"code": "DURATION_STEP_INVALID", "path": f"{path}.duration_ms", "message": "duration_ms должен быть кратен 500 мс"})
            total += dur
            if require_timeline:
                if "start_ms" in shot and shot.get("start_ms") != cursor:
                    errors.append({
                        "code": "TIMELINE_START_MISMATCH",
                        "path": f"{path}.start_ms",
                        "message": f"start_ms должен быть {cursor} (полуоткрытые интервалы без пропусков/дублей)",
                    })
                if "end_ms" in shot and shot.get("end_ms") != cursor + dur:
                    errors.append({
                        "code": "TIMELINE_END_MISMATCH",
                        "path": f"{path}.end_ms",
                        "message": f"end_ms должен быть {cursor + dur}",
                    })
            cursor += dur if isinstance(dur, int) and not isinstance(dur, bool) else 0
        errors.extend(_camera_semantic_errors(shot, path))
    if total != 15000:
        errors.append({
            "code": "DURATION_SUM_INVALID",
            "path": "$.shots",
            "message": f"сумма duration_ms должна быть 15000, получено {total}",
        })
    if require_timeline and cursor != 15000:
        errors.append({
            "code": "TIMELINE_END_INVALID",
            "path": "$.shots",
            "message": f"последний end_ms должен быть 15000, получено {cursor}",
        })
    return errors


def _raise_errors(errors: list[dict[str, Any]], default_code: str = "STORYBOARD_INVALID") -> None:
    if not errors:
        return
    code = str(errors[0].get("code") or default_code)
    msg = str(errors[0].get("message") or "Раскадровка не прошла валидацию")
    raise StoryboardError(code, msg, details={"errors": errors})


def _record_quality_rejection(
    db,
    *,
    project_id: str,
    task_id: str | None,
    action: str,
    errors: list[dict[str, Any]],
    metrics: dict[str, Any],
    previous_metrics: dict[str, Any] | None = None,
    candidate_hash: str | None = None,
    base_revision: int | None = None,
) -> dict[str, Any]:
    """Зафиксировать отказ гейта и вернуть номер круга/разрешён ли ретрай."""
    ensure_tables()
    q = db.query(CinemaStoryboardQualityCheck).filter(
        CinemaStoryboardQualityCheck.project_id == project_id,
        CinemaStoryboardQualityCheck.action == action,
        CinemaStoryboardQualityCheck.status == "rejected",
    )
    if task_id is None:
        q = q.filter(CinemaStoryboardQualityCheck.task_id.is_(None))
    else:
        q = q.filter(CinemaStoryboardQualityCheck.task_id == str(task_id))
    used = int(q.count())
    round_no = used + 1
    max_rounds = int(quality.MAX_REWORK_ROUNDS)
    exhausted = round_no >= max_rounds
    top_code = str((errors[0] if errors else {}).get("code") or "QUALITY_GATE_FAILED")
    row = CinemaStoryboardQualityCheck(
        project_id=project_id,
        task_id=str(task_id) if task_id else None,
        action=action,
        round=round_no,
        status="rejected",
        error_code=top_code,
        errors_json=json.dumps(errors, ensure_ascii=False, default=str),
        metrics_json=json.dumps(metrics or {}, ensure_ascii=False, default=str),
        previous_metrics_json=(
            json.dumps(previous_metrics, ensure_ascii=False, default=str)
            if previous_metrics is not None else None
        ),
        candidate_hash=candidate_hash,
        base_revision=base_revision,
    )
    db.add(row)
    db.commit()
    return {
        "round": round_no,
        "max_rounds": max_rounds,
        "rounds_left": max(0, max_rounds - round_no),
        "retryable": not exhausted,
        "exhausted": exhausted,
    }


def _task_query_text(db, task_id: str | None) -> str:
    """Реальное сообщение пользователя текущей задачи (не reason от LLM)."""
    if not task_id:
        return ""
    task = db.query(AgentTask).filter(AgentTask.id == str(task_id)).first()
    return str(task.query or "") if task else ""


def _default_gate_overrides() -> dict[str, Any]:
    return {
        "explicit": False,
        "allow_weak_motion": False,
        "allow_adjacent_repeat": False,
        "allow_many_static": False,
        "allow_low_light": False,
        "deny_weak_motion": False,
        "deny_adjacent_repeat": False,
        "deny_many_static": False,
        "deny_low_light": False,
        "evidence": [],
        "denials": [],
    }


def _load_user_policy(db, project_id: str) -> dict[str, Any]:
    ensure_tables()
    row = (
        db.query(CinemaStoryboardUserPolicy)
        .filter(CinemaStoryboardUserPolicy.project_id == project_id)
        .first()
    )
    if row is None:
        return {
            "constraints": [],
            "prohibitions": [],
            "overrides": _default_gate_overrides(),
        }
    def _loads(value: str | None, default: Any) -> Any:
        try:
            return json.loads(value) if value else default
        except Exception:  # noqa: BLE001
            return default
    overrides = _default_gate_overrides()
    stored_overrides = _loads(row.overrides_json, {})
    if isinstance(stored_overrides, dict):
        overrides.update(stored_overrides)
    return {
        "constraints": _loads(row.constraints_json, []),
        "prohibitions": _loads(row.prohibitions_json, []),
        "overrides": overrides,
    }


def _resolve_user_policy(
    db,
    project_id: str,
    task_id: str | None,
    shots: list[dict[str, Any]],
    *,
    target_shot_id: str | None = None,
) -> dict[str, Any]:
    """Прочитать/обновить и сохранить требования пользователя уровня проекта.

    Требования и разрешения из первой задачи сохраняются при последующих правках
    других планов; отрицания «не разрешаю...» снимают ранее выданные allow_*.
    """
    text = _task_query_text(db, task_id)
    constraints = quality.parse_motion_constraints(text, shots, target_shot_id=target_shot_id)
    prohibitions = quality.parse_motion_prohibitions(text, shots, target_shot_id=target_shot_id)
    overrides = quality.parse_gate_overrides(text)
    stored = _load_user_policy(db, project_id)
    merged = quality.merge_user_policy(
        stored,
        constraints=constraints,
        prohibitions=prohibitions,
        overrides=overrides,
    )
    changed = bool(text and (
        constraints
        or prohibitions
        or overrides.get("explicit")
        or overrides.get("denials")
    ))
    if changed:
        row = (
            db.query(CinemaStoryboardUserPolicy)
            .filter(CinemaStoryboardUserPolicy.project_id == project_id)
            .first()
        )
        if row is None:
            row = CinemaStoryboardUserPolicy(project_id=project_id)
            db.add(row)
        row.constraints_json = json.dumps(merged["constraints"], ensure_ascii=False)
        row.prohibitions_json = json.dumps(merged["prohibitions"], ensure_ascii=False)
        row.overrides_json = json.dumps(merged["overrides"], ensure_ascii=False)
        row.updated_by_task_id = str(task_id) if task_id else None
        db.commit()
    return merged


def _enrich_user_conflicts(
    errors: list[dict[str, Any]],
    constraints: list[dict[str, Any]],
) -> bool:
    """Если гейт конфликтует с явным требованием пользователя — не даём LLM подменить
    движение молча: помечаем ошибки как требующие решения пользователя."""
    if not errors or not constraints:
        return False
    by_shot = {str(c.get("shot_id")): c for c in constraints}
    requires_user_decision = False
    labels = {
        "dolly_in": "приближение",
        "dolly_out": "отдаление",
        "dolly": "dolly",
        "arc": "облёт по дуге",
        "static": "статичная камера",
    }
    for err in errors:
        code = str(err.get("code") or "")
        if code == "USER_MOTION_CONSTRAINT_VIOLATION":
            continue
        hits: list[dict[str, Any]] = []
        if code == "ADJACENT_MOTION_REPEAT":
            for sid in (err.get("from_shot_id"), err.get("to_shot_id")):
                if str(sid) in by_shot:
                    hits.append(by_shot[str(sid)])
        elif code in ("MOTION_TOO_WEAK", "LIGHTING_TOO_DARK"):
            if str(err.get("shot_id")) in by_shot:
                hits.append(by_shot[str(err.get("shot_id"))])
        elif code == "INSUFFICIENT_MOTION":
            hits.extend(c for c in constraints if c.get("required_motion") == "static")
        if not hits:
            continue
        constraint = hits[0]
        options = quality.constraint_options(constraint)
        idx = int(constraint.get("shot_index") or 0) + 1
        required = str(constraint.get("required_motion") or "")
        err["requires_user_decision"] = True
        err["user_constraint"] = constraint
        err["options"] = options
        err["message"] = (
            f"{err.get('message') or ''} Пользователь явно задал для плана {idx} "
            f"«{labels.get(required, required)}» — не подменяй движение ради гейта. "
            "Объясни конфликт и предложи варианты: " + "; ".join(options) + "."
        )
        requires_user_decision = True
    return requires_user_decision


def _quality_error_code(errors: list[dict[str, Any]]) -> str:
    if not errors:
        return "QUALITY_GATE_FAILED"
    # Сначала показываем конкретную ошибку плана (слабое движение/свет/повтор),
    # и только если сам план валиден, а метрики ухудшились — VERSION_REGRESSION.
    for item in errors:
        if item.get("code") != "VERSION_REGRESSION":
            return str(item.get("code") or "QUALITY_GATE_FAILED")
    return "VERSION_REGRESSION"


def _raise_quality_failure(
    *,
    errors: list[dict[str, Any]],
    rework: dict[str, Any],
    metrics: dict[str, Any],
    previous_metrics: dict[str, Any] | None = None,
    quality_gate: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    code = _quality_error_code(errors)
    message = str((errors[0] if errors else {}).get("message") or "Раскадровка не прошла гейт качества")
    if rework.get("exhausted"):
        message = (
            f"{message} Круги автоматической переделки исчерпаны "
            f"({rework.get('round')}/{rework.get('max_rounds')}) — нужна новая команда или ручная правка."
        )
    details: dict[str, Any] = {
        "quality_gate_failed": True,
        "errors": errors,
        "metrics": metrics,
        "previous_metrics": previous_metrics,
        "rework": rework,
        "rework_round": rework.get("round"),
        "max_rework_rounds": rework.get("max_rounds"),
        "rework_exhausted": bool(rework.get("exhausted")),
        "retryable": bool(rework.get("retryable")),
        "requires_user_decision": bool(rework.get("requires_user_decision")),
    }
    if quality_gate is not None:
        details["quality_gate"] = quality_gate
    if extra:
        details.update(extra)
    raise StoryboardError(code, message, details=details, retryable=bool(rework.get("retryable")))


def validate_input_payload(
    *,
    logline: Any,
    visual_intent: Any,
    shots: Any,
    audio: Any,
    unresolved_constraints: Any,
) -> dict[str, Any]:
    """Строгая проверка пользовательской части до сборки документа."""
    finite = _non_finite({
        "logline": logline,
        "visual_intent": visual_intent,
        "shots": shots,
        "audio": audio,
        "unresolved_constraints": unresolved_constraints,
    })
    _raise_errors(finite, "NON_FINITE_NUMBER")
    payload = {
        "logline": logline,
        "visual_intent": visual_intent,
        "shots": shots,
        "audio": audio,
        "unresolved_constraints": unresolved_constraints if unresolved_constraints is not None else [],
    }
    schema_errors = _jsonschema_errors(payload, _input_schema())
    if schema_errors:
        raise StoryboardError(
            "STORYBOARD_SCHEMA_INVALID",
            "Раскадровка не соответствует cinema/storyboard/v1",
            details={"errors": schema_errors},
        )
    _raise_errors(_semantic_errors(payload["shots"], require_timeline=False))
    return payload


def _normalize_shots(shots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    cursor = 0
    for shot in shots:
        s = copy.deepcopy(shot)
        dur = int(s["duration_ms"])
        s["start_ms"] = cursor
        s["end_ms"] = cursor + dur
        # порядок ключей фиксируем для детерминированного JSON
        normalized.append({
            "shot_id": s["shot_id"],
            "purpose": s["purpose"],
            "duration_ms": dur,
            "start_ms": s["start_ms"],
            "end_ms": s["end_ms"],
            "shot_size": s["shot_size"],
            "camera": s["camera"],
            "lighting": s["lighting"],
            "transition": s["transition"],
        })
        cursor += dur
    return normalized


def execution_payload(doc: dict[str, Any]) -> dict[str, Any]:
    """Нормализованная исполняемая часть для hash (без нарратива/provenance/метаданных)."""
    return {
        "template": doc.get("template"),
        "template_version": doc.get("template_version"),
        "duration_ms": doc.get("duration_ms"),
        "aspect_ratio": doc.get("aspect_ratio"),
        "shots": [
            {
                "shot_id": s.get("shot_id"),
                "duration_ms": s.get("duration_ms"),
                "shot_size": s.get("shot_size"),
                "camera": s.get("camera"),
                "lighting": s.get("lighting"),
                "transition": s.get("transition"),
            }
            for s in doc.get("shots", [])
        ],
        "audio": doc.get("audio"),
    }


def compute_storyboard_hash(doc_or_payload: dict[str, Any]) -> str:
    payload = doc_or_payload
    if "storyboard_hash" in doc_or_payload or "schema_version" in doc_or_payload:
        payload = execution_payload(doc_or_payload)
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_document(doc: dict[str, Any]) -> dict[str, Any]:
    finite = _non_finite(doc)
    _raise_errors(finite, "NON_FINITE_NUMBER")
    schema_errors = _jsonschema_errors(doc, load_schema())
    if schema_errors:
        raise StoryboardError(
            "STORYBOARD_SCHEMA_INVALID",
            "Документ раскадровки не соответствует cinema/storyboard/v1",
            details={"errors": schema_errors},
        )
    _raise_errors(_semantic_errors(doc.get("shots", []), require_timeline=True))
    expected = compute_storyboard_hash(doc)
    if doc.get("storyboard_hash") != expected:
        raise StoryboardError(
            "STORYBOARD_HASH_MISMATCH",
            "storyboard_hash не совпадает с нормализованной исполняемой частью",
            details={"expected": expected, "actual": doc.get("storyboard_hash")},
        )
    return doc


def build_document(
    *,
    project_id: str,
    revision: int,
    brief: dict[str, Any],
    provenance: list[dict[str, Any]],
    logline: str,
    visual_intent: str,
    shots: list[dict[str, Any]],
    audio: dict[str, Any],
    unresolved_constraints: list[dict[str, Any]],
) -> dict[str, Any]:
    normalized_shots = _normalize_shots(shots)
    doc: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "project_id": project_id,
        "revision": revision,
        "brief": brief,
        "provenance": provenance,
        "duration_ms": 15000,
        "aspect_ratio": "16:9",
        "template": "orbit_storyboard",
        "template_version": "1.0",
        "logline": logline,
        "visual_intent": visual_intent,
        "shots": normalized_shots,
        "audio": audio,
        "unresolved_constraints": unresolved_constraints or [],
        "storyboard_hash": "0" * 64,
    }
    doc["storyboard_hash"] = compute_storyboard_hash(doc)
    validate_document(doc)
    return doc


def frame_ranges(shots_or_doc: list[dict[str, Any]] | dict[str, Any], fps: int) -> list[dict[str, Any]]:
    """Явное отображение [start_ms,end_ms) → 1-indexed кадры без пропусков/дублей."""
    if isinstance(shots_or_doc, dict):
        shots = shots_or_doc.get("shots", [])
    else:
        shots = shots_or_doc
    if fps not in (6, 12, 24):
        raise StoryboardError("UNSUPPORTED_FPS", f"Поддержаны fps 6/12/24, получено {fps}")
    out: list[dict[str, Any]] = []
    cursor = 0
    for shot in shots:
        dur = int(shot["duration_ms"])
        start_ms = cursor
        end_ms = cursor + dur
        first = int(math.floor(start_ms * fps / 1000.0)) + 1
        last = int(math.floor((end_ms - 1) * fps / 1000.0)) + 1
        out.append({
            "shot_id": shot.get("shot_id"),
            "start_ms": start_ms,
            "end_ms": end_ms,
            "fps": fps,
            "first_frame": first,
            "last_frame": last,
            "frame_count": last - first + 1,
        })
        cursor += dur
    return out


# ── Работа с БД ────────────────────────────────────────────────────

def _session(session: Any | None = None) -> tuple[Any, bool]:
    if session is not None:
        return session, False
    return SessionLocal(), True


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _project_dict(project: CinemaStoryboardProject) -> dict[str, Any]:
    return {
        "project_id": project.id,
        "status": project.status,
        "schema_version": project.schema_version,
        "current_revision": project.current_revision,
        "latest_hash": project.latest_hash,
        "created_by_task_id": project.created_by_task_id,
        "active_task_id": project.active_task_id,
        "normalized_brief": project.normalized_brief,
        "original_request": project.original_request,
        "cancel_reason": project.cancel_reason,
        "created_at": _iso(project.created_at),
        "updated_at": _iso(project.updated_at),
    }


def _approval_dict(row: CinemaStoryboardApproval) -> dict[str, Any]:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "revision": row.revision,
        "storyboard_hash": row.storyboard_hash,
        "status": row.status,
        "requested_at": _iso(row.requested_at),
        "decided_at": _iso(row.decided_at),
        "decided_by": row.decided_by,
        "decision_text": row.decision_text,
        "task_id": row.task_id,
    }


def _get_project(db, project_id: str) -> CinemaStoryboardProject:
    project = (
        db.query(CinemaStoryboardProject)
        .filter(CinemaStoryboardProject.id == project_id)
        .first()
    )
    if not project:
        raise StoryboardError("PROJECT_NOT_FOUND", f"Проект раскадровки {project_id} не найден")
    return project


def _get_revision_row(db, project_id: str, revision: int | None = None) -> CinemaStoryboardRevision:
    project = _get_project(db, project_id)
    rev = revision if revision is not None else project.current_revision
    if rev is None:
        raise StoryboardError("REVISION_NOT_FOUND", "У проекта ещё нет сохранённых версий раскадровки")
    row = (
        db.query(CinemaStoryboardRevision)
        .filter(
            CinemaStoryboardRevision.project_id == project_id,
            CinemaStoryboardRevision.revision == int(rev),
        )
        .first()
    )
    if not row:
        raise StoryboardError("REVISION_NOT_FOUND", f"Версия {rev} проекта {project_id} не найдена")
    return row


def _approval_for(db, project_id: str, revision: int) -> CinemaStoryboardApproval | None:
    return (
        db.query(CinemaStoryboardApproval)
        .filter(
            CinemaStoryboardApproval.project_id == project_id,
            CinemaStoryboardApproval.revision == int(revision),
        )
        .first()
    )


def _final_approval_dict(row: CinemaStoryboardFinalApproval | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": row.id,
        "project_id": row.project_id,
        "revision": row.revision,
        "storyboard_hash": row.storyboard_hash,
        "draft_job_id": row.draft_job_id,
        "status": row.status,
        "decided_at": _iso(row.decided_at),
        "decided_by": row.decided_by,
        "decision_text": row.decision_text,
        "task_id": row.task_id,
    }


def _final_approval_for(db, project_id: str, revision: int) -> CinemaStoryboardFinalApproval | None:
    return (
        db.query(CinemaStoryboardFinalApproval)
        .filter(
            CinemaStoryboardFinalApproval.project_id == project_id,
            CinemaStoryboardFinalApproval.revision == int(revision),
        )
        .first()
    )


def _pending_for(db, project_id: str) -> CinemaStoryboardApproval | None:
    return (
        db.query(CinemaStoryboardApproval)
        .filter(
            CinemaStoryboardApproval.project_id == project_id,
            CinemaStoryboardApproval.status == "pending",
        )
        .order_by(CinemaStoryboardApproval.revision.desc())
        .first()
    )


def _revision_summary(row: CinemaStoryboardRevision) -> dict[str, Any]:
    return {
        "revision": row.revision,
        "storyboard_hash": row.storyboard_hash,
        "schema_version": row.schema_version,
        "created_at": _iso(row.created_at),
        "created_by_role": row.created_by_role,
        "task_id": row.task_id,
    }


def _set_status(project: CinemaStoryboardProject, new_status: str) -> None:
    if new_status not in PROJECT_STATUSES:
        raise StoryboardError("INVALID_STATE", f"Неизвестное состояние проекта: {new_status}")
    if new_status == project.status:
        return
    allowed = VALID_TRANSITIONS.get(project.status, set())
    if new_status not in allowed:
        raise StoryboardError(
            "INVALID_STATE_TRANSITION",
            f"Переход {project.status} → {new_status} запрещён",
            details={"from": project.status, "to": new_status, "allowed": sorted(allowed)},
        )
    project.status = new_status


def ensure_tables() -> None:
    from database import engine

    for model in (
        CinemaStoryboardProject,
        CinemaStoryboardRevision,
        CinemaStoryboardApproval,
        CinemaStoryboardContribution,
        CinemaStoryboardUsage,
        CinemaStoryboardQualityCheck,
        CinemaStoryboardPreview,
        CinemaStoryboardUserPolicy,
        CinemaStoryboardVariantSet,
        CinemaStoryboardVariant,
        CinemaStoryboardRenderJob,
        CinemaStoryboardFinalApproval,
    ):
        model.__table__.create(bind=engine, checkfirst=True)


def start_project(
    brief: str,
    *,
    task_id: str | None = None,
    original_request: str | None = None,
    request_id: str | None = None,
    session: Any | None = None,
) -> dict[str, Any]:
    if not isinstance(brief, str) or not brief.strip():
        raise StoryboardError("BRIEF_REQUIRED", "brief должен быть непустой строкой")
    if len(brief.strip()) > 4000:
        raise StoryboardError("BRIEF_TOO_LONG", "brief длиннее 4000 символов")
    normalized = " ".join(brief.split())
    db, own = _session(session)
    try:
        if request_id:
            existing = (
                db.query(CinemaStoryboardProject)
                .filter(CinemaStoryboardProject.request_id == request_id)
                .first()
            )
            if existing:
                return {
                    "ok": True,
                    "idempotent": True,
                    "project": _project_dict(existing),
                    "capabilities_version": SCHEMA_VERSION,
                }
        orig = original_request
        if not orig and task_id:
            task = db.query(AgentTask).filter(AgentTask.id == task_id).first()
            if task and task.query:
                orig = task.query
        orig = (orig or brief).strip()
        if len(orig) > 8000:
            orig = orig[:8000]
        project_id = f"sbp_{uuid.uuid4().hex[:12]}"
        project = CinemaStoryboardProject(
            id=project_id,
            status="brief",
            schema_version=SCHEMA_VERSION,
            original_request=orig,
            normalized_brief=normalized,
            request_id=request_id,
            created_by_task_id=task_id,
            active_task_id=task_id,
        )
        db.add(project)
        db.flush()
        _set_status(project, "planning")
        db.commit()
        db.refresh(project)
        return {
            "ok": True,
            "project_id": project.id,
            "status": project.status,
            "schema_version": SCHEMA_VERSION,
            "brief": {"original_request": orig, "normalized_brief": normalized},
            "next_step": "делегируйте сценаристу/оператору/художнику/монтажёру и сохраните revision",
            "render_available": False,
        }
    finally:
        if own:
            db.close()


def authorize_team_call(
    *,
    task_id: str | None,
    project_id: str | None,
    coordinator_role: str,
    target_role: str,
    prompt: str,
    session: Any | None = None,
) -> dict[str, Any]:
    """Проверить право/бюджет вызова специалиста и создать running-запись."""
    if coordinator_role != COORDINATOR_ROLE:
        raise StoryboardError("DELEGATION_FORBIDDEN", "Делегировать специалистам может только cinema_creative_director")
    if target_role not in SPECIALIST_ROLES:
        raise StoryboardError(
            "DELEGATION_TARGET_FORBIDDEN",
            f"Цель '{target_role}' не входит в творческую команду",
            details={"allowed": list(SPECIALIST_ROLES)},
        )
    if not task_id:
        raise StoryboardError("TASK_ID_REQUIRED", "Для учёта вызовов команды нужен task_id прогона")
    db, own = _session(session)
    try:
        project = None
        if project_id:
            project = _get_project(db, project_id)
            if project.status in ("cancelled", "failed", "completed"):
                raise StoryboardError(
                    "PROJECT_NOT_ACTIVE",
                    f"Проект {project_id} в состоянии {project.status}: новые вызовы специалистов запрещены",
                )
        rows = (
            db.query(CinemaStoryboardContribution)
            .filter(CinemaStoryboardContribution.task_id == task_id)
            .all()
        )
        base_calls = sum(1 for r in rows if r.call_kind == "base" and r.role == target_role)
        extra_total = sum(1 for r in rows if r.call_kind == "extra")
        if base_calls >= MAX_BASE_PER_SPECIALIST:
            if extra_total >= MAX_EXTRA_TOTAL:
                raise StoryboardError(
                    "TEAM_BUDGET_EXCEEDED",
                    (
                        "Исчерпан лимит обращений творческой команды: 1 базовый ответ на "
                        f"специалиста + {MAX_EXTRA_TOTAL} дополнительных на цикл"
                    ),
                    details={
                        "target_role": target_role,
                        "base_calls": base_calls,
                        "extra_total": extra_total,
                        "extra_limit": MAX_EXTRA_TOTAL,
                    },
                )
            call_kind = "extra"
        else:
            call_kind = "base"
        contrib = CinemaStoryboardContribution(
            project_id=project.id if project else project_id,
            task_id=task_id,
            coordinator_role=coordinator_role,
            role=target_role,
            call_kind=call_kind,
            status="running",
            prompt_hash=hashlib.sha256((prompt or "").encode("utf-8")).hexdigest(),
        )
        db.add(contrib)
        db.commit()
        db.refresh(contrib)
        return {
            "ok": True,
            "contribution_id": contrib.id,
            "call_kind": call_kind,
            "role": target_role,
            "budget": {"extra_used": extra_total + (1 if call_kind == "extra" else 0), "extra_limit": MAX_EXTRA_TOTAL},
        }
    finally:
        if own:
            db.close()


def finish_team_call(
    contribution_id: str,
    *,
    status: str,
    content_text: str | None = None,
    content_json: Any | None = None,
    model: str | None = None,
    mode: str | None = None,
    duration_ms: int | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    cost_usd: float | None = None,
    error: str | None = None,
    subtask_id: str | None = None,
    session: Any | None = None,
) -> dict[str, Any]:
    db, own = _session(session)
    try:
        row = (
            db.query(CinemaStoryboardContribution)
            .filter(CinemaStoryboardContribution.id == contribution_id)
            .first()
        )
        if not row:
            raise StoryboardError("CONTRIBUTION_NOT_FOUND", f"Вклад {contribution_id} не найден")
        final_status = status
        project_cancelled = False
        if row.project_id:
            project = (
                db.query(CinemaStoryboardProject)
                .filter(CinemaStoryboardProject.id == row.project_id)
                .first()
            )
            if project and project.status == "cancelled":
                project_cancelled = True
                if final_status == "completed":
                    final_status = "cancelled"
        row.status = final_status
        row.content_text = content_text
        if content_json is not None:
            row.content_json = json.dumps(content_json, ensure_ascii=False, default=str)
        row.model = model or row.model
        row.mode = mode or row.mode
        row.duration_ms = duration_ms
        row.tokens_in = tokens_in
        row.tokens_out = tokens_out
        row.cost_usd = None  # фактического биллинга нет: null, не ноль
        row.error = error
        row.subtask_id = subtask_id or row.subtask_id
        db.commit()
        return {
            "ok": True,
            "contribution_id": row.id,
            "status": row.status,
            "project_cancelled": project_cancelled,
        }
    finally:
        if own:
            db.close()


def record_model_usage(
    *,
    task_id: str | None,
    role: str,
    model: str | None,
    model_name: str | None = None,
    project_id: str | None = None,
    mode: str | None = None,
    call_kind: str = "coordinator_round",
    duration_ms: int | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    session: Any | None = None,
) -> str | None:
    """Записать фактический LLM-вызов творческой роли (cost_usd всегда null без биллинга)."""
    db, own = _session(session)
    try:
        row = CinemaStoryboardUsage(
            task_id=task_id,
            project_id=project_id,
            role=role,
            model=model or model_name,
            mode=mode,
            call_kind=call_kind,
            duration_ms=duration_ms,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=None,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id
    finally:
        if own:
            db.close()


def team_budget_status(task_id: str | None, *, session: Any | None = None) -> dict[str, Any]:
    if not task_id:
        return {"calls": {}, "extra_used": 0, "extra_limit": MAX_EXTRA_TOTAL}
    db, own = _session(session)
    try:
        rows = (
            db.query(CinemaStoryboardContribution)
            .filter(CinemaStoryboardContribution.task_id == task_id)
            .all()
        )
        calls: dict[str, int] = {}
        for r in rows:
            calls[r.role] = calls.get(r.role, 0) + 1
        return {
            "calls": calls,
            "extra_used": sum(1 for r in rows if r.call_kind == "extra"),
            "extra_limit": MAX_EXTRA_TOTAL,
        }
    finally:
        if own:
            db.close()


def _aggregate_tokens(rows: list[Any], attr: str) -> int | None:
    vals = [getattr(r, attr) for r in rows if getattr(r, attr) is not None]
    if not vals:
        return None
    return int(sum(vals))


def build_provenance(
    db,
    *,
    project: CinemaStoryboardProject,
    task_id: str | None,
    base_provenance: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Собрать provenance по ролям для текущей revision (base + вклад текущей задачи)."""
    by_role: dict[str, dict[str, Any]] = {
        str(e.get("role")): copy.deepcopy(e)
        for e in (base_provenance or [])
        if isinstance(e, dict) and e.get("role")
    }
    if task_id:
        contribs = (
            db.query(CinemaStoryboardContribution)
            .filter(
                CinemaStoryboardContribution.task_id == task_id,
                CinemaStoryboardContribution.status == "completed",
            )
            .all()
        )
        grouped: dict[str, list[CinemaStoryboardContribution]] = {}
        for c in contribs:
            if c.role in SPECIALIST_ROLES:
                grouped.setdefault(c.role, []).append(c)
        for role, rows in grouped.items():
            latest_model = next((r.model for r in reversed(rows) if r.model), "unknown")
            by_role[role] = {
                "role": role,
                "model": latest_model,
                "task_id": task_id,
                "duration_ms": int(sum(r.duration_ms or 0 for r in rows)),
                "tokens_in": _aggregate_tokens(rows, "tokens_in"),
                "tokens_out": _aggregate_tokens(rows, "tokens_out"),
                "cost_usd": None,
                "contributions_count": len(rows),
            }
        usage_rows = (
            db.query(CinemaStoryboardUsage)
            .filter(
                CinemaStoryboardUsage.task_id == task_id,
                CinemaStoryboardUsage.role == COORDINATOR_ROLE,
            )
            .all()
        )
        if usage_rows:
            latest_model = next((u.model for u in reversed(usage_rows) if u.model), "unknown")
            by_role[COORDINATOR_ROLE] = {
                "role": COORDINATOR_ROLE,
                "model": latest_model,
                "task_id": task_id,
                "duration_ms": int(sum(u.duration_ms or 0 for u in usage_rows)),
                "tokens_in": _aggregate_tokens(usage_rows, "tokens_in"),
                "tokens_out": _aggregate_tokens(usage_rows, "tokens_out"),
                "cost_usd": None,
                "contributions_count": len(usage_rows),
            }
    if COORDINATOR_ROLE not in by_role:
        # Честный fallback для сервисных тестов без LLM-вызова; в реальном чате usage есть.
        by_role[COORDINATOR_ROLE] = {
            "role": COORDINATOR_ROLE,
            "model": "unknown",
            "task_id": task_id,
            "duration_ms": 0,
            "tokens_in": None,
            "tokens_out": None,
            "cost_usd": None,
            "contributions_count": 1,
        }
    order = [COORDINATOR_ROLE] + list(SPECIALIST_ROLES)
    return [by_role[r] for r in order if r in by_role]


def _require_team_contributions(
    db,
    *,
    task_id: str | None,
    project_id: str,
    required_roles: tuple[str, ...] | None,
    min_specialists: int = 0,
) -> list[str]:
    if not task_id:
        return []
    rows = (
        db.query(CinemaStoryboardContribution)
        .filter(
            CinemaStoryboardContribution.task_id == task_id,
            CinemaStoryboardContribution.status == "completed",
        )
        .all()
    )
    present = {r.role for r in rows if r.role in SPECIALIST_ROLES and (r.project_id in (None, project_id))}
    missing: list[str] = []
    if required_roles:
        missing = [r for r in required_roles if r not in present]
    if min_specialists and len(present) < min_specialists:
        missing = missing or ["SPECIALIST"]
    if missing:
        raise StoryboardError(
            "TEAM_CONTRIBUTIONS_MISSING",
            "Для этой версии не хватает фактического вклада специалистов",
            details={"missing_roles": missing, "present_roles": sorted(present), "task_id": task_id},
        )
    return sorted(present)


def save_revision(
    project_id: str,
    *,
    task_id: str | None,
    logline: str,
    visual_intent: str,
    shots: list[dict[str, Any]],
    audio: dict[str, Any],
    unresolved_constraints: list[dict[str, Any]] | None = None,
    brief: str | None = None,
    session: Any | None = None,
) -> dict[str, Any]:
    db, own = _session(session)
    try:
        project = _get_project(db, project_id)
        if project.status in ("cancelled", "failed", "completed"):
            raise StoryboardError(
                "PROJECT_NOT_ACTIVE",
                f"Проект {project_id} в состоянии {project.status}: сохранение новой версии запрещено",
            )
        if project.current_revision is not None:
            raise StoryboardError(
                "USE_REVISE_SHOT",
                "У проекта уже есть раскадровка: адресная правка выполняется через cinema_storyboard_revise_shot",
                details={"current_revision": project.current_revision},
            )
        payload = validate_input_payload(
            logline=logline,
            visual_intent=visual_intent,
            shots=shots,
            audio=audio,
            unresolved_constraints=unresolved_constraints or [],
        )
        # P6.4: жёсткие гейты кодом до сохранения версии. Явные требования пользователя
        # (тип движения/static) и явные разрешения читаются только из AgentTask.query.
        user_policy = _resolve_user_policy(db, project.id, task_id, payload["shots"])
        user_constraints = user_policy["constraints"]
        user_prohibitions = user_policy["prohibitions"]
        gate_overrides = user_policy["overrides"]
        quality_eval = quality.evaluate_storyboard_quality(payload["shots"], policy=gate_overrides)
        mismatch_errors = (
            quality.motion_constraint_errors(payload["shots"], user_constraints)
            + quality.motion_prohibition_errors(payload["shots"], user_prohibitions)
        )
        requires_user_decision = _enrich_user_conflicts(quality_eval["errors"], user_constraints)
        all_errors = mismatch_errors + list(quality_eval["errors"])
        if all_errors:
            rework = _record_quality_rejection(
                db,
                project_id=project.id,
                task_id=task_id,
                action="save_revision",
                errors=all_errors,
                metrics=quality_eval["metrics"],
            )
            if requires_user_decision:
                rework["retryable"] = False
                rework["requires_user_decision"] = True
            _raise_quality_failure(
                errors=all_errors,
                rework=rework,
                metrics=quality_eval["metrics"],
                quality_gate=quality_eval,
                extra={
                    "user_constraints": user_constraints,
                    "user_prohibitions": user_prohibitions,
                    "gate_overrides": gate_overrides,
                    "requires_user_decision": requires_user_decision,
                },
            )
        present_roles = _require_team_contributions(
            db,
            task_id=task_id,
            project_id=project_id,
            required_roles=SPECIALIST_ROLES,
        )
        provenance = build_provenance(db, project=project, task_id=task_id)
        brief_obj = {
            "original_request": project.original_request or (brief or project.normalized_brief or ""),
            "normalized_brief": " ".join((brief or project.normalized_brief or "").split()),
        }
        if not brief_obj["normalized_brief"]:
            raise StoryboardError("BRIEF_REQUIRED", "Не найден brief проекта")
        doc = build_document(
            project_id=project.id,
            revision=1,
            brief=brief_obj,
            provenance=provenance,
            logline=payload["logline"],
            visual_intent=payload["visual_intent"],
            shots=payload["shots"],
            audio=payload["audio"],
            unresolved_constraints=payload["unresolved_constraints"],
        )
        rev_row = CinemaStoryboardRevision(
            project_id=project.id,
            revision=1,
            schema_version=SCHEMA_VERSION,
            brief_json=json.dumps(brief_obj, ensure_ascii=False),
            storyboard_json=json.dumps(doc, ensure_ascii=False, indent=2),
            normalized_spec_json=json.dumps(execution_payload(doc), ensure_ascii=False, sort_keys=True),
            storyboard_hash=doc["storyboard_hash"],
            provenance_json=json.dumps(provenance, ensure_ascii=False),
            unresolved_json=json.dumps(doc["unresolved_constraints"], ensure_ascii=False),
            created_by_role=COORDINATOR_ROLE,
            task_id=task_id,
        )
        db.add(rev_row)
        _set_status(project, "awaiting_approval")
        project.current_revision = 1
        project.latest_hash = doc["storyboard_hash"]
        project.active_task_id = task_id
        db.flush()
        approval = CinemaStoryboardApproval(
            project_id=project.id,
            revision=1,
            storyboard_hash=doc["storyboard_hash"],
            status="pending",
        )
        db.add(approval)
        db.commit()
        db.refresh(approval)
        return {
            "ok": True,
            "project_id": project.id,
            "revision": 1,
            "status": project.status,
            "storyboard": doc,
            "storyboard_hash": doc["storyboard_hash"],
            "approval": _approval_dict(approval),
            "quality_gate": {
                "ok": True,
                "metrics": quality_eval["metrics"],
                "regressions": [],
            },
            "contributions_roles": present_roles,
            "render_available": False,
            "render_jobs_started": 0,
            "message": (
                "Раскадровка сохранена и ожидает согласования пользователя. "
                "После одобрения доступны control/draft/preview; final — только по отдельному явному разрешению."
            ),
        }
    finally:
        if own:
            db.close()


def revise_shot(
    project_id: str,
    *,
    revision: int,
    shot_id: str,
    patch: dict[str, Any],
    task_id: str | None = None,
    redistributions: dict[str, dict[str, Any]] | None = None,
    reason: str = "",
    session: Any | None = None,
) -> dict[str, Any]:
    db, own = _session(session)
    try:
        project = _get_project(db, project_id)
        if project.status in ("cancelled", "failed", "completed"):
            raise StoryboardError(
                "PROJECT_NOT_ACTIVE",
                f"Проект {project_id} в состоянии {project.status}: правка запрещена",
            )
        if project.current_revision != int(revision):
            raise StoryboardError(
                "STALE_REVISION",
                f"Правка возможна только для текущей revision; текущая — {project.current_revision}, передана — {revision}",
                details={"current_revision": project.current_revision, "requested_revision": revision},
            )
        base_row = _get_revision_row(db, project_id, revision)
        base_doc = json.loads(base_row.storyboard_json)
        if not isinstance(patch, dict) or not patch:
            raise StoryboardError("NO_CHANGES", "patch должен быть непустым объектом изменений shot")
        allowed_patch_keys = {"purpose", "duration_ms", "shot_size", "camera", "lighting", "transition"}
        unknown = sorted(set(patch) - allowed_patch_keys)
        if unknown:
            raise StoryboardError(
                "UNKNOWN_FIELD",
                "В patch есть неизвестные/неразрешённые поля",
                details={"unknown_fields": unknown, "allowed_fields": sorted(allowed_patch_keys)},
            )
        if "shot_id" in patch:
            raise StoryboardError("SHOT_ID_IMMUTABLE", "shot_id нельзя менять в patch")
        base_shots = copy.deepcopy(base_doc["shots"])
        by_shot = {s["shot_id"]: s for s in base_shots}
        if shot_id not in by_shot:
            raise StoryboardError("SHOT_NOT_FOUND", f"План {shot_id} не найден", details={"shots": list(by_shot)})
        redistributions = redistributions or {}
        if not isinstance(redistributions, dict):
            raise StoryboardError("REDISTRIBUTION_INVALID", "redistributions должен быть объектом shot_id → {duration_ms}")
        if shot_id in redistributions:
            raise StoryboardError("REDISTRIBUTION_INVALID", "Целевой shot нельзя одновременно менять через patch и redistributions")
        for rid, rpatch in redistributions.items():
            if rid not in by_shot:
                raise StoryboardError("SHOT_NOT_FOUND", f"План {rid} из redistributions не найден")
            if not isinstance(rpatch, dict) or not rpatch:
                raise StoryboardError("REDISTRIBUTION_INVALID", f"redistributions[{rid}] должен быть непустым объектом")
            runknown = sorted(set(rpatch) - {"duration_ms"})
            if runknown:
                raise StoryboardError(
                    "DISTRIBUTION_FIELD_NOT_ALLOWED",
                    f"redistributions[{rid}] может менять только duration_ms",
                    details={"unknown_fields": runknown},
                )
        old_durations = {s["shot_id"]: int(s["duration_ms"]) for s in base_shots}
        # Фиксируем снимок ДО применения patch: иначе сравнение old/new смотрит в один объект
        # и правка только камеры/света ошибочно даёт NO_CHANGES.
        before_shots = copy.deepcopy(base_shots)
        # Применяем patch только к целевому плану; redistributions — только duration_ms других.
        for key, value in patch.items():
            by_shot[shot_id][key] = copy.deepcopy(value)
        for rid, rpatch in redistributions.items():
            by_shot[rid]["duration_ms"] = copy.deepcopy(rpatch["duration_ms"])
        input_shots = []
        for s in base_shots:
            s_in = {k: copy.deepcopy(s[k]) for k in _SHOT_INPUT_REQUIRED}
            input_shots.append(s_in)
        payload = validate_input_payload(
            logline=base_doc["logline"],
            visual_intent=base_doc["visual_intent"],
            shots=input_shots,
            audio=base_doc["audio"],
            unresolved_constraints=base_doc.get("unresolved_constraints") or [],
        )
        # Сравнение до/после по всем планам: изменённые поля и длительности
        affected: list[dict[str, Any]] = []
        new_by_shot = {s["shot_id"]: s for s in payload["shots"]}
        for old_s, new_s in zip(before_shots, payload["shots"]):
            sid = old_s["shot_id"]
            changed_fields: list[str] = []
            for key in _SHOT_INPUT_REQUIRED:
                if key == "shot_id":
                    continue
                if old_s.get(key) != new_s.get(key):
                    changed_fields.append(key)
            if changed_fields or old_durations[sid] != int(new_s["duration_ms"]):
                affected.append({
                    "shot_id": sid,
                    "changed_fields": changed_fields,
                    "duration_ms_before": old_durations[sid],
                    "duration_ms_after": int(new_s["duration_ms"]),
                })
        if not affected:
            raise StoryboardError("NO_CHANGES", "Изменения не меняют ни один план")
        # По контракту P6.1 меняем только целевой shot (и явные duration-перераспределения).
        allowed_changed = {shot_id} | set(redistributions)
        unexpected = [a["shot_id"] for a in affected if a["shot_id"] not in allowed_changed]
        if unexpected:
            raise StoryboardError(
                "UNEXPECTED_SHOT_CHANGE",
                "Правка затронула планы, которые не были указаны явно",
                details={"unexpected_shots": unexpected, "affected": affected},
            )
        # P6.4: блокируют только жёсткие пороги плана. Явные требования пользователя
        # (тип движения/static) нельзя подменять ради гейта; явные разрешения
        # пользователя («разрешаю исключение...») снимают конкретное правило кодом.
        user_policy = _resolve_user_policy(
            db, project.id, task_id, payload["shots"], target_shot_id=shot_id,
        )
        user_constraints = user_policy["constraints"]
        user_prohibitions = user_policy["prohibitions"]
        gate_overrides = user_policy["overrides"]
        candidate_quality = quality.evaluate_storyboard_quality(payload["shots"], policy=gate_overrides)
        base_quality = quality.evaluate_storyboard_quality(base_doc.get("shots") or [])
        mismatch_errors = (
            quality.motion_constraint_errors(payload["shots"], user_constraints)
            + quality.motion_prohibition_errors(payload["shots"], user_prohibitions)
        )
        requires_user_decision = _enrich_user_conflicts(candidate_quality["errors"], user_constraints)
        candidate_errors = mismatch_errors + list(candidate_quality["errors"])
        metric_regressions = quality.compare_metrics(base_quality["metrics"], candidate_quality["metrics"])
        changes = quality.metric_changes(base_quality["metrics"], candidate_quality["metrics"])
        if candidate_errors:
            rework = _record_quality_rejection(
                db,
                project_id=project.id,
                task_id=task_id,
                action="revise_shot",
                errors=candidate_errors,
                metrics=candidate_quality["metrics"],
                previous_metrics=base_quality["metrics"],
                base_revision=int(revision),
            )
            if requires_user_decision:
                rework["retryable"] = False
                rework["requires_user_decision"] = True
            _raise_quality_failure(
                errors=candidate_errors,
                rework=rework,
                metrics=candidate_quality["metrics"],
                previous_metrics=base_quality["metrics"],
                quality_gate=candidate_quality,
                extra={
                    "base_revision": int(revision),
                    "current_revision_preserved": int(revision),
                    "metric_changes": changes,
                    "metric_regressions": metric_regressions,
                    "version_rule": "thresholds_only",
                    "user_constraints": user_constraints,
                    "user_prohibitions": user_prohibitions,
                    "gate_overrides": gate_overrides,
                    "requires_user_decision": requires_user_decision,
                },
            )
        present_roles = _require_team_contributions(
            db,
            task_id=task_id,
            project_id=project_id,
            required_roles=None,
            min_specialists=1,
        )
        base_prov = json.loads(base_row.provenance_json or "[]")
        provenance = build_provenance(
            db, project=project, task_id=task_id, base_provenance=base_prov
        )
        new_rev = int(revision) + 1
        doc = build_document(
            project_id=project.id,
            revision=new_rev,
            brief=base_doc["brief"],
            provenance=provenance,
            logline=base_doc["logline"],
            visual_intent=base_doc["visual_intent"],
            shots=payload["shots"],
            audio=payload["audio"],
            unresolved_constraints=payload["unresolved_constraints"],
        )
        rev_row = CinemaStoryboardRevision(
            project_id=project.id,
            revision=new_rev,
            schema_version=SCHEMA_VERSION,
            brief_json=base_row.brief_json,
            storyboard_json=json.dumps(doc, ensure_ascii=False, indent=2),
            normalized_spec_json=json.dumps(execution_payload(doc), ensure_ascii=False, sort_keys=True),
            storyboard_hash=doc["storyboard_hash"],
            provenance_json=json.dumps(provenance, ensure_ascii=False),
            unresolved_json=json.dumps(doc["unresolved_constraints"], ensure_ascii=False),
            created_by_role=COORDINATOR_ROLE,
            task_id=task_id,
        )
        db.add(rev_row)
        # Снимаем pending-согласование старой версии; исторические approved не переписываем.
        for old_appr in (
            db.query(CinemaStoryboardApproval)
            .filter(
                CinemaStoryboardApproval.project_id == project.id,
                CinemaStoryboardApproval.status == "pending",
            )
            .all()
        ):
            old_appr.status = "superseded"
        _set_status(project, "awaiting_approval")
        project.current_revision = new_rev
        project.latest_hash = doc["storyboard_hash"]
        project.active_task_id = task_id
        db.flush()
        approval = CinemaStoryboardApproval(
            project_id=project.id,
            revision=new_rev,
            storyboard_hash=doc["storyboard_hash"],
            status="pending",
        )
        db.add(approval)
        db.commit()
        db.refresh(approval)
        changed_durations = [
            {
                "shot_id": a["shot_id"],
                "before_ms": a["duration_ms_before"],
                "after_ms": a["duration_ms_after"],
                "delta_ms": a["duration_ms_after"] - a["duration_ms_before"],
            }
            for a in affected
            if a["duration_ms_before"] != a["duration_ms_after"]
        ]
        return {
            "ok": True,
            "project_id": project.id,
            "revision": new_rev,
            "base_revision": int(revision),
            "status": project.status,
            "storyboard": doc,
            "storyboard_hash": doc["storyboard_hash"],
            "affected_shots": affected,
            "changed_durations": changed_durations,
            "quality_gate": {
                "ok": True,
                "metrics": candidate_quality["metrics"],
                "previous_metrics": base_quality["metrics"],
                "errors": [],
                "metric_changes": changes,
                "metric_regressions": metric_regressions,
                "version_rule": "thresholds_only",
                "user_constraints": user_constraints,
                "user_prohibitions": user_prohibitions,
                "gate_overrides": gate_overrides,
                "overrides_applied": candidate_quality.get("overrides_applied") or [],
            },
            "old_revision_preserved": True,
            "approval": _approval_dict(approval),
            "previous_approval_withdrawn": True,
            "reason": reason,
            "contributions_roles": present_roles,
            "render_available": False,
            "render_jobs_started": 0,
            "message": "Создана новая revision; прежняя сохранена, ожидается согласование новой версии.",
        }
    finally:
        if own:
            db.close()


def _approval_scope_check(
    db, project_id: str, revision: int, user_text: str, *, require_pending: bool = True
) -> dict[str, Any]:
    """Проверить явную команду одобрения именно этой версии/проекта.

    При обсуждении/цитате/вопросе/условии/отрицании состояние не меняется:
    возвращается USER_APPROVAL_REQUIRED с просьбой уточнить решение.
    """
    text = str(user_text or "").strip()
    parsed, reason = _parse_approval_command(text)
    if parsed is None:
        raise StoryboardError(
            "USER_APPROVAL_REQUIRED",
            (
                "Нужна явная команда одобрения в текущем сообщении пользователя "
                f"(формат: «{APPROVAL_FORMAT_HINT}»); обсуждение, цитата, вопрос, "
                "условие или отрицание согласием не являются"
            ),
            details={
                "reason": reason,
                "user_text_present": bool(text),
                "clarification_required": True,
                "expected_format": APPROVAL_FORMAT_HINT,
            },
        )
    mentioned_projects = {m.group(0).lower() for m in PROJECT_MENTION_RE.finditer(text)}
    if len(mentioned_projects) > 1:
        raise StoryboardError(
            "APPROVAL_PROJECT_MISMATCH",
            "В сообщении упомянуто несколько project_id — уточните один",
            details={"mentioned": sorted(mentioned_projects), "target": project_id},
        )
    if mentioned_projects and project_id.lower() not in mentioned_projects:
        raise StoryboardError(
            "APPROVAL_PROJECT_MISMATCH",
            "В сообщении указан другой project_id",
            details={"mentioned": sorted(mentioned_projects), "target": project_id},
        )
    mentioned_rev = parsed.get("revision")
    if mentioned_rev is not None and mentioned_rev != int(revision):
        raise StoryboardError(
            "APPROVAL_REVISION_MISMATCH",
            f"В сообщении указана версия {mentioned_rev}, а не {revision}",
            details={"mentioned_revision": mentioned_rev, "target_revision": revision},
        )
    if not require_pending:
        return parsed
    candidates = (
        db.query(CinemaStoryboardProject)
        .filter(CinemaStoryboardProject.status == "awaiting_approval")
        .all()
    )
    if mentioned_projects:
        candidates = [p for p in candidates if p.id.lower() in mentioned_projects]
    if mentioned_rev is not None:
        candidates = [p for p in candidates if p.current_revision == mentioned_rev]
    if not candidates:
        raise StoryboardError(
            "NO_PENDING_APPROVAL",
            "Нет ожидающей согласования раскадровки для этого сообщения",
            details={"project_id": project_id, "revision": revision},
        )
    if len(candidates) > 1:
        raise StoryboardError(
            "APPROVAL_AMBIGUOUS",
            "Несколько раскадровок ожидают согласования — уточните project_id и версию",
            details={
                "candidates": [
                    {"project_id": p.id, "revision": p.current_revision} for p in candidates
                ],
                "clarification_required": True,
                "expected_format": APPROVAL_FORMAT_HINT,
            },
        )
    if candidates[0].id != project_id:
        raise StoryboardError(
            "APPROVAL_PROJECT_MISMATCH",
            "Единственная ожидающая раскадровка относится к другому project_id",
            details={"pending_project_id": candidates[0].id},
        )
    return parsed


def approve_revision(
    project_id: str,
    *,
    revision: int,
    storyboard_hash: str,
    task_id: str | None,
    user_text: str | None = None,
    session: Any | None = None,
) -> dict[str, Any]:
    db, own = _session(session)
    try:
        project = _get_project(db, project_id)
        if project.status in ("cancelled", "failed", "completed"):
            raise StoryboardError("PROJECT_NOT_ACTIVE", f"Проект {project_id} в состоянии {project.status}")
        rev_row = _get_revision_row(db, project_id, revision)
        if str(storyboard_hash or "") != rev_row.storyboard_hash:
            raise StoryboardError(
                "APPROVAL_HASH_MISMATCH",
                "hash не совпадает с сохранённой revision: одобрение относится к другой версии/содержимому",
                details={"expected": rev_row.storyboard_hash, "actual": storyboard_hash},
            )
        approval = _approval_for(db, project_id, int(revision))
        if not approval or approval.storyboard_hash != rev_row.storyboard_hash:
            raise StoryboardError("APPROVAL_NOT_FOUND", "Для этой revision нет записи согласования")
        text, _task = _bound_user_text(
            db,
            task_id,
            user_text,
            error_code="USER_APPROVAL_REQUIRED",
            expected_format=APPROVAL_FORMAT_HINT,
        )
        if approval.status == "approved" and project.current_revision == int(revision):
            _approval_scope_check(db, project_id, int(revision), text, require_pending=False)
            return {
                "ok": True,
                "idempotent": True,
                "project_id": project_id,
                "revision": int(revision),
                "storyboard_hash": rev_row.storyboard_hash,
                "status": project.status,
                "approval": _approval_dict(approval),
                "render_available": True,
                "render_jobs_started": 0,
                "message": "Эта версия уже согласована; повтор события не создаёт новое действие/рендер.",
            }
        if int(revision) != int(project.current_revision or 0):
            raise StoryboardError(
                "STALE_REVISION",
                "Согласовать можно только текущую ожидающую revision; старая версия устарела",
                details={"current_revision": project.current_revision, "requested_revision": revision},
            )
        if project.status != "awaiting_approval" or approval.status != "pending":
            raise StoryboardError(
                "REVISION_NOT_PENDING",
                f"Проект/revision не ожидает согласования (project={project.status}, approval={approval.status})",
            )
        _approval_scope_check(db, project_id, int(revision), text)
        approval.status = "approved"
        approval.decided_at = datetime.utcnow()
        approval.decided_by = "user"
        approval.decision_text = str(text)[:500]
        approval.task_id = task_id
        _set_status(project, "approved")
        db.commit()
        db.refresh(approval)
        return {
            "ok": True,
            "idempotent": False,
            "project_id": project_id,
            "revision": int(revision),
            "storyboard_hash": rev_row.storyboard_hash,
            "status": project.status,
            "approval": _approval_dict(approval),
            "render_available": True,
            "render_jobs_started": 0,
            "next_step": (
                "После одобрения доступны control/draft/preview через очередь Cinema; "
                "final — только после отдельного явного разрешения пользователя на конкретную revision/hash и показанный draft"
            ),
            "message": (
                "Раскадровка согласована пользователем. В P6.3 доступны control/draft/preview через очередь Cinema; "
                "final требует отдельного явного разрешения пользователя и не запускается автоматически."
            ),
        }
    finally:
        if own:
            db.close()


def _final_approval_scope_check(db, project_id: str, revision: int, text: str) -> dict[str, Any]:
    parsed, reason = _parse_final_approval_command(text)
    if parsed is None:
        raise StoryboardError(
            "USER_FINAL_APPROVAL_REQUIRED",
            (
                "Нужна явная отдельная команда разрешения final в текущем сообщении пользователя "
                f"(формат: «{FINAL_APPROVAL_FORMAT_HINT}»); цитаты, вопросы, условия, отрицания "
                "и обычное одобрение версии не являются разрешением final"
            ),
            details={
                "reason": reason,
                "expected_format": FINAL_APPROVAL_FORMAT_HINT,
                "clarification_required": True,
            },
        )
    mentioned_projects = {m.group(0).lower() for m in PROJECT_MENTION_RE.finditer(text)}
    if len(mentioned_projects) > 1:
        raise StoryboardError(
            "FINAL_APPROVAL_PROJECT_MISMATCH",
            "В сообщении упомянуто несколько project_id — уточните один",
            details={"mentioned": sorted(mentioned_projects), "target": project_id},
        )
    if mentioned_projects and project_id.lower() not in mentioned_projects:
        raise StoryboardError(
            "FINAL_APPROVAL_PROJECT_MISMATCH",
            "В сообщении указан другой project_id",
            details={"mentioned": sorted(mentioned_projects), "target": project_id},
        )
    if int(parsed["revision"]) != int(revision):
        raise StoryboardError(
            "FINAL_APPROVAL_REVISION_MISMATCH",
            f"В сообщении указана версия {parsed['revision']}, а не {revision}",
            details={"mentioned_revision": parsed["revision"], "target_revision": revision},
        )
    return parsed


def _cached_preview_qa_gate(
    db,
    project_id: str,
    revision: int,
    storyboard_hash: str,
    job_id: str | None = None,
) -> dict[str, Any] | None:
    """Прочитать уже посчитанный QA-гейт черновика, если preview кэширован."""
    q = db.query(CinemaStoryboardPreview).filter(
        CinemaStoryboardPreview.project_id == project_id,
        CinemaStoryboardPreview.revision == int(revision),
        CinemaStoryboardPreview.storyboard_hash == storyboard_hash,
    )
    if job_id:
        q = q.filter(CinemaStoryboardPreview.job_id == job_id)
    row = q.order_by(CinemaStoryboardPreview.created_at.desc()).first()
    if row is None or not row.qa_json:
        return None
    try:
        data = json.loads(row.qa_json)
    except Exception:  # noqa: BLE001
        return None
    gate = data.get("quality_gate") if isinstance(data, dict) else None
    if isinstance(gate, dict):
        return gate
    # fallback для старых кэшей: тёмные кадры уже были явным браком
    if isinstance(data, dict) and data.get("dark_frames"):
        return {
            "ok": False,
            "blocked": True,
            "available": True,
            "errors": [{
                "code": "QA_TOO_DARK",
                "message": "Проверка отмечает тёмный кадр — черновик не принят гейтом качества.",
            }],
            "metrics": {"dark_frames": data.get("dark_frames")},
            "note": "Гейт качества: черновик не принят — тёмный кадр",
        }
    return None


def approve_final_revision(
    project_id: str,
    *,
    revision: int,
    storyboard_hash: str,
    task_id: str | None,
    user_text: str | None = None,
    draft_job_id: str | None = None,
    session: Any | None = None,
) -> dict[str, Any]:
    """P6.3: отдельное явное разрешение пользователя на final конкретной revision/hash.

    Возможно только после успешного draft/preview этой revision (статус review).
    Привязка: project_id + revision + storyboard_hash + draft_job_id + реальный AgentTask.
    """
    db, own = _session(session)
    try:
        project = _get_project(db, project_id)
        if project.status in ("cancelled", "failed", "completed"):
            raise StoryboardError("PROJECT_NOT_ACTIVE", f"Проект {project_id} в состоянии {project.status}")
        rev_row = _get_revision_row(db, project_id, revision)
        if str(storyboard_hash or "") != rev_row.storyboard_hash:
            raise StoryboardError(
                "STORYBOARD_HASH_MISMATCH",
                "hash не совпадает с сохранённой revision: разрешение final относится к другой версии/содержимому",
                details={"expected": rev_row.storyboard_hash, "actual": storyboard_hash},
            )
        base_approval = _approval_for(db, project_id, int(revision))
        if (
            not base_approval
            or base_approval.status != "approved"
            or base_approval.storyboard_hash != rev_row.storyboard_hash
        ):
            raise StoryboardError(
                "APPROVAL_REQUIRED",
                "Сначала нужно действующее согласие пользователя на эту revision; final-разрешение его не заменяет",
            )
        if int(revision) != int(project.current_revision or 0):
            raise StoryboardError(
                "STALE_REVISION",
                "Разрешить final можно только для текущей revision; старая версия устарела",
                details={"current_revision": project.current_revision, "requested_revision": revision},
            )
        text, _task = _bound_user_text(
            db,
            task_id,
            user_text,
            error_code="USER_FINAL_APPROVAL_REQUIRED",
            expected_format=FINAL_APPROVAL_FORMAT_HINT,
        )
        _final_approval_scope_check(db, project_id, int(revision), text)
        requested_job = str(draft_job_id).strip() if draft_job_id else None
        existing = _final_approval_for(db, project_id, int(revision))
        if (
            existing is not None
            and existing.status == "approved"
            and existing.storyboard_hash == rev_row.storyboard_hash
            and (requested_job is None or existing.draft_job_id == requested_job)
        ):
            return {
                "ok": True,
                "idempotent": True,
                "project_id": project_id,
                "revision": int(revision),
                "storyboard_hash": rev_row.storyboard_hash,
                "draft_job_id": existing.draft_job_id,
                "final_approval": _final_approval_dict(existing),
                "render_jobs_started": 0,
                "render_available": True,
                "message": "Отдельное разрешение final для этой revision уже зафиксировано; повтор не создаёт новое действие.",
            }
        if project.status != "review":
            raise StoryboardError(
                "FINAL_REQUIRES_DRAFT_REVIEW",
                "Отдельное разрешение final возможно только после успешного draft/preview и показа пользователю (статус review)",
                details={"project_status": project.status, "current_revision": project.current_revision},
            )
        q = db.query(CinemaStoryboardRenderJob).filter(
            CinemaStoryboardRenderJob.project_id == project_id,
            CinemaStoryboardRenderJob.revision == int(revision),
            CinemaStoryboardRenderJob.storyboard_hash == rev_row.storyboard_hash,
            CinemaStoryboardRenderJob.profile.in_(("draft", "preview")),
            CinemaStoryboardRenderJob.state == "succeeded",
        )
        if requested_job:
            q = q.filter(CinemaStoryboardRenderJob.job_id == requested_job)
        draft_row = q.order_by(CinemaStoryboardRenderJob.created_at.desc()).first()
        if draft_row is None or not draft_row.job_id:
            raise StoryboardError(
                "FINAL_REQUIRES_DRAFT",
                "Нет успешно завершённого draft/preview этой revision для отдельного разрешения final",
                details={"project_id": project_id, "revision": int(revision), "draft_job_id": requested_job},
            )
        qa_gate = _cached_preview_qa_gate(
            db, project_id, int(revision), rev_row.storyboard_hash, draft_row.job_id,
        )
        if qa_gate and (qa_gate.get("blocked") or qa_gate.get("ok") is False):
            raise StoryboardError(
                "QA_GATE_BLOCKED",
                "Черновик не прошёл гейт качества (яркость/целостность): final запрещён до исправления.",
                details={
                    "revision": int(revision),
                    "draft_job_id": draft_row.job_id,
                    "quality_gate": qa_gate,
                },
            )
        row = existing or CinemaStoryboardFinalApproval(
            project_id=project_id,
            revision=int(revision),
            storyboard_hash=rev_row.storyboard_hash,
        )
        if existing is None:
            db.add(row)
        row.storyboard_hash = rev_row.storyboard_hash
        row.draft_job_id = draft_row.job_id
        row.status = "approved"
        row.decided_at = datetime.utcnow()
        row.decided_by = "user"
        row.decision_text = str(text)[:500]
        row.task_id = task_id
        db.commit()
        db.refresh(row)
        return {
            "ok": True,
            "idempotent": False,
            "project_id": project_id,
            "revision": int(revision),
            "storyboard_hash": rev_row.storyboard_hash,
            "draft_job_id": draft_row.job_id,
            "final_approval": _final_approval_dict(row),
            "render_jobs_started": 0,
            "render_available": True,
            "next_step": "final разрешён пользователем для этой revision/hash; запускай его только отдельным действием/запросом, не автоматически",
            "message": (
                "Пользователь отдельно разрешил финальный рендер указанной revision. "
                "Разрешение привязано к revision/hash и показанному draft; новый монтаж/новая revision его не наследуют."
            ),
        }
    finally:
        if own:
            db.close()


def _render_job_dict(row: CinemaStoryboardRenderJob, *, live: dict[str, Any] | None = None) -> dict[str, Any]:
    state = (live or {}).get("state") or row.state
    out = {
        "id": row.id,
        "project_id": row.project_id,
        "revision": row.revision,
        "storyboard_hash": row.storyboard_hash,
        "profile": row.profile,
        "request_id": row.request_id,
        "cinema_project_id": row.cinema_project_id,
        "cinema_revision": row.cinema_revision,
        "job_id": row.job_id,
        "state": state,
        "output_dir": (live or {}).get("output_dir") or row.output_dir,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }
    if live:
        for key in ("phase", "frames_total", "frames_done", "frames_verified", "frames_remaining",
                    "progress", "video", "contact_sheet", "audio", "error", "timings", "backend"):
            if key in live:
                out[key] = live.get(key)
    return out


_RENDER_ACTIVE_STATES = ("queued", "running")
_RENDER_READY_PROFILES = ("draft", "preview")
_RENDER_TERMINAL_STATES = ("succeeded", "failed", "cancelled", "interrupted")
_RENDER_PROFILES = ("control", "draft", "preview", "final")


def _refresh_render_rows(db, rows):
    """Обновить live-состояния строк; возвращает ({row.id: live}, changed)."""
    live_by_id: dict[str, dict[str, Any] | None] = {}
    changed = False
    for row in rows:
        live: dict[str, Any] | None = None
        if row.job_id and row.state not in _RENDER_TERMINAL_STATES:
            try:
                from services import storyboard_render as bridge
                live = bridge.job_status(row.job_id)
                new_state = live.get("state")
                if new_state and new_state != row.state:
                    row.state = new_state
                    row.output_dir = live.get("output_dir") or row.output_dir
                    changed = True
            except Exception:  # noqa: BLE001 — статус Cinema не должен ломать чтение проекта
                live = None
        live_by_id[row.id] = live
    return live_by_id, changed


def _render_jobs_for_project(db, project_id: str, *, revision: int | None = None) -> list[dict[str, Any]]:
    """Вернуть render jobs (с live-статусом) и обновить производственный статус.

    Переход rendering → review/completed определяется только текущей revision и её
    hash: старая успешная версия, контрольные кадры без draft/preview и failed не
    завершают ожидание; успешный final завершает проект (completed); чтение
    исторической revision производственный статус не меняет.
    """
    project = _get_project(db, project_id)
    q = db.query(CinemaStoryboardRenderJob).filter(CinemaStoryboardRenderJob.project_id == project_id)
    if revision is not None:
        q = q.filter(CinemaStoryboardRenderJob.revision == int(revision))
    rows = q.order_by(CinemaStoryboardRenderJob.created_at.desc()).all()
    live_by_id, changed = _refresh_render_rows(db, rows)
    touches_current = revision is None or int(revision) == int(project.current_revision or 0)
    if touches_current and project.status == "rendering" and project.current_revision is not None:
        current_rev_row = _get_revision_row(db, project_id, int(project.current_revision))
        current_hash = current_rev_row.storyboard_hash
        current_jobs = [
            row for row in rows
            if row.revision == int(project.current_revision) and row.storyboard_hash == current_hash
        ]
        has_active = any(row.state in _RENDER_ACTIVE_STATES for row in current_jobs)
        has_ready = any(
            row.profile in _RENDER_READY_PROFILES and row.state == "succeeded"
            for row in current_jobs
        )
        has_final = any(
            row.profile == "final" and row.state == "succeeded"
            for row in current_jobs
        )
        if has_final and not has_active:
            _set_status(project, "completed")
            changed = True
        elif has_ready and not has_active:
            _set_status(project, "review")
            changed = True
    if changed:
        db.commit()
    if revision is not None:
        rows = [row for row in rows if row.revision == int(revision)]
    return [_render_job_dict(row, live=live_by_id.get(row.id)) for row in rows]


def enqueue_render(
    project_id: str,
    *,
    revision: int,
    storyboard_hash: str,
    profile: str = "draft",
    task_id: str | None = None,
    session: Any | None = None,
) -> dict[str, Any]:
    """P6.3: поставить control/draft/preview в очередь; final — только по отдельному разрешению."""
    from services import storyboard_render as bridge

    db, own = _session(session)
    try:
        project = _get_project(db, project_id)
        rev_row = _get_revision_row(db, project_id, revision)
        if str(storyboard_hash or "") != rev_row.storyboard_hash:
            raise StoryboardError(
                "STORYBOARD_HASH_MISMATCH",
                "hash не совпадает с revision",
                details={"expected": rev_row.storyboard_hash, "actual": storyboard_hash},
            )
        if project.current_revision != int(revision) or project.status not in ("approved", "rendering", "review"):
            raise StoryboardError(
                "APPROVAL_REQUIRED",
                "Передать в рендер можно только текущую согласованную revision (approved/rendering/review)",
                details={"project_status": project.status, "current_revision": project.current_revision},
            )
        approval = _approval_for(db, project_id, int(revision))
        if not approval or approval.status != "approved" or approval.storyboard_hash != rev_row.storyboard_hash:
            raise StoryboardError("APPROVAL_REQUIRED", "Нет действующего одобрения этой revision/hash")
        if profile not in _RENDER_PROFILES:
            raise StoryboardError(
                "INVALID_PROFILE",
                f"Неизвестный профиль {profile}; доступны {list(_RENDER_PROFILES)}",
            )
        if profile == "final":
            final_approval = _final_approval_for(db, project_id, int(revision))
            if (
                final_approval is None
                or final_approval.status != "approved"
                or final_approval.storyboard_hash != rev_row.storyboard_hash
                or not final_approval.draft_job_id
            ):
                raise StoryboardError(
                    "FINAL_REQUIRES_SEPARATE_APPROVAL",
                    "final не запускается автоматически: нужно отдельное явное разрешение пользователя "
                    f"на эту revision/hash после показанного draft ({FINAL_APPROVAL_FORMAT_HINT})",
                    details={
                        "profile": profile,
                        "expected_format": FINAL_APPROVAL_FORMAT_HINT,
                        "required_tool": "cinema_storyboard_approve_final",
                        "draft_job_id": final_approval.draft_job_id if final_approval else None,
                    },
                )
            qa_gate = _cached_preview_qa_gate(
                db, project_id, int(revision), rev_row.storyboard_hash, final_approval.draft_job_id,
            )
            if qa_gate and (qa_gate.get("blocked") or qa_gate.get("ok") is False):
                raise StoryboardError(
                    "QA_GATE_BLOCKED",
                    "Черновик не прошёл гейт качества: final запрещён до исправления.",
                    details={"revision": int(revision), "quality_gate": qa_gate},
                )
        suffix = ":p63" if profile == "final" else ":p62"
        request_id = f"sbp:{project_id}:r{int(revision)}:{rev_row.storyboard_hash[:12]}:{profile}{suffix}"
        existing = (
            db.query(CinemaStoryboardRenderJob)
            .filter(CinemaStoryboardRenderJob.request_id == request_id)
            .first()
        )
        if existing is not None:
            live = None
            if existing.job_id:
                try:
                    live = bridge.job_status(existing.job_id)
                except Exception:  # noqa: BLE001
                    live = None
            return {
                "ok": True,
                "idempotent": True,
                "project_id": project_id,
                "revision": int(revision),
                "storyboard_hash": rev_row.storyboard_hash,
                "profile": profile,
                "request_id": request_id,
                "render_jobs_started": 0,
                "cinema_project_id": existing.cinema_project_id,
                "cinema_revision": existing.cinema_revision,
                **_render_job_dict(existing, live=live),
            }
        latest_binding = (
            db.query(CinemaStoryboardRenderJob)
            .filter(
                CinemaStoryboardRenderJob.project_id == project_id,
                CinemaStoryboardRenderJob.cinema_project_id.isnot(None),
                CinemaStoryboardRenderJob.cinema_revision.isnot(None),
            )
            .order_by(CinemaStoryboardRenderJob.created_at.desc())
            .first()
        )
        doc = json.loads(rev_row.storyboard_json)
        result = bridge.enqueue_render(
            doc,
            profile=profile,
            request_id=request_id,
            cinema_project_id=latest_binding.cinema_project_id if latest_binding else None,
            cinema_revision=latest_binding.cinema_revision if latest_binding else None,
            audio=bool((doc.get("audio") or {}).get("enabled")) if profile != "control" else False,
        )
        row = CinemaStoryboardRenderJob(
            project_id=project_id,
            revision=int(revision),
            storyboard_hash=rev_row.storyboard_hash,
            profile=profile,
            request_id=request_id,
            cinema_project_id=result.get("cinema_project_id"),
            cinema_revision=result.get("cinema_revision"),
            job_id=result.get("job_id"),
            state=result.get("state"),
            output_dir=result.get("output_dir"),
        )
        db.add(row)
        if project.status in ("approved", "review"):
            _set_status(project, "rendering")
        project.active_task_id = task_id or project.active_task_id
        db.commit()
        db.refresh(row)
        payload = _render_job_dict(row, live=result)
        payload.update({
            "ok": True,
            "idempotent": bool(result.get("idempotent")),
            "project_id": project_id,
            "revision": int(revision),
            "storyboard_hash": rev_row.storyboard_hash,
            "profile": profile,
            "request_id": request_id,
            "render_jobs_started": 1,
            "cinema_project_id": result.get("cinema_project_id"),
            "cinema_revision": result.get("cinema_revision"),
            "cinema_revision_hash": result.get("cinema_revision_hash"),
            "message": (
                "Задание поставлено в существующую очередь Cinema. Для control — не более 9 кадров; "
                "для draft/preview — полный ролик; final — только при отдельном явном разрешении пользователя."
            ),
        })
        return payload
    finally:
        if own:
            db.close()


def publish_preview(
    project_id: str,
    *,
    revision: int,
    job_id: str | None = None,
    frames: list[int] | None = None,
    include_video: bool = False,
    task_id: str | None = None,
    title: str | None = None,
    session: Any | None = None,
) -> dict[str, Any]:
    """Опубликовать <=9 уменьшенных контрольных кадров задания storyboard в артефакты DSM."""
    from services import storyboard_render as bridge

    db, own = _session(session)
    try:
        project = _get_project(db, project_id)
        rev_row = _get_revision_row(db, project_id, revision)
        q = db.query(CinemaStoryboardRenderJob).filter(
            CinemaStoryboardRenderJob.project_id == project_id,
            CinemaStoryboardRenderJob.revision == int(revision),
            CinemaStoryboardRenderJob.storyboard_hash == rev_row.storyboard_hash,
        )
        if job_id:
            q = q.filter(CinemaStoryboardRenderJob.job_id == job_id)
        row = q.order_by(CinemaStoryboardRenderJob.created_at.desc()).first()
        if row is None or not row.job_id:
            raise StoryboardError(
                "RENDER_JOB_NOT_FOUND",
                "Для этой storyboard-версии нет задания Cinema",
                details={"project_id": project_id, "revision": int(revision), "job_id": job_id},
            )
        if frames is not None:
            if len(frames) > 9:
                raise StoryboardError("TOO_MANY_CONTROL_FRAMES", "Максимум 9 контрольных кадров")
        result = bridge.publish_preview(
            row.job_id,
            task_id=task_id or "",
            project_id=project_id,
            revision=int(revision),
            storyboard_hash=rev_row.storyboard_hash,
            frames=frames,
            include_video=bool(include_video),
            title=title or f"Раскадровка {project_id} · rev {int(revision)}",
        )
        result["profile"] = row.profile
        return result
    finally:
        if own:
            db.close()


def cancel_project(
    project_id: str,
    *,
    reason: str = "",
    task_id: str | None = None,
    user_text: str | None = None,
    session: Any | None = None,
) -> dict[str, Any]:
    db, own = _session(session)
    try:
        project = _get_project(db, project_id)
        text, _task = _bound_user_text(
            db,
            task_id,
            user_text,
            error_code="USER_CANCEL_REQUIRED",
            expected_format=CANCEL_FORMAT_HINT,
        )
        parsed, reason_code = _parse_cancel_command(text)
        if parsed is None:
            raise StoryboardError(
                "USER_CANCEL_REQUIRED",
                (
                    "Нужна явная команда отмены в текущем сообщении пользователя "
                    f"(формат: «{CANCEL_FORMAT_HINT}»); обсуждение, цитата, вопрос, "
                    "условие или отрицание отменой не являются"
                ),
                details={
                    "reason": reason_code,
                    "user_text_present": bool(text),
                    "clarification_required": True,
                    "expected_format": CANCEL_FORMAT_HINT,
                },
            )
        mentioned_projects = {m.group(0).lower() for m in PROJECT_MENTION_RE.finditer(text)}
        if len(mentioned_projects) > 1:
            raise StoryboardError(
                "CANCEL_PROJECT_MISMATCH",
                "В сообщении упомянуто несколько project_id — уточните один",
                details={"mentioned": sorted(mentioned_projects), "target": project_id},
            )
        if mentioned_projects and next(iter(mentioned_projects)) != project_id.lower():
            raise StoryboardError(
                "CANCEL_PROJECT_MISMATCH",
                "В сообщении указан другой project_id",
                details={"mentioned": sorted(mentioned_projects), "target": project_id},
            )
        explicit_project = parsed.get("project_id") or (
            next(iter(mentioned_projects)) if mentioned_projects else None
        )
        active_statuses = (
            "brief",
            "planning",
            "awaiting_approval",
            "approved",
            "rendering",
            "review",
        )
        if not explicit_project:
            active = (
                db.query(CinemaStoryboardProject)
                .filter(CinemaStoryboardProject.status.in_(active_statuses))
                .all()
            )
            if len(active) > 1:
                raise StoryboardError(
                    "CANCEL_AMBIGUOUS",
                    "Несколько активных раскадровок — укажите project_id в команде отмены",
                    details={
                        "candidates": [
                            {"project_id": p.id, "status": p.status, "revision": p.current_revision}
                            for p in active
                        ],
                        "clarification_required": True,
                        "expected_format": CANCEL_FORMAT_HINT,
                    },
                )
            if len(active) == 1 and active[0].id != project_id:
                raise StoryboardError(
                    "CANCEL_PROJECT_MISMATCH",
                    "Единственный активный проект относится к другому project_id",
                    details={"active_project_id": active[0].id, "target": project_id},
                )
        if project.status == "cancelled":
            return {"ok": True, "idempotent": True, "project": _project_dict(project), "render_jobs_started": 0}
        if project.status in ("completed", "failed"):
            raise StoryboardError(
                "PROJECT_NOT_ACTIVE",
                f"Нельзя отменить проект в терминальном состоянии {project.status}",
            )
        _set_status(project, "cancelled")
        project.cancel_reason = (reason or "cancelled by user")[:1000]
        project.active_task_id = None
        for appr in (
            db.query(CinemaStoryboardApproval)
            .filter(
                CinemaStoryboardApproval.project_id == project_id,
                CinemaStoryboardApproval.status == "pending",
            )
            .all()
        ):
            appr.status = "withdrawn"
        active_render_jobs = (
            db.query(CinemaStoryboardRenderJob)
            .filter(
                CinemaStoryboardRenderJob.project_id == project_id,
                CinemaStoryboardRenderJob.state.in_(("queued", "running")),
            )
            .all()
        )
        db.commit()
        db.refresh(project)
        cancelled_jobs: list[dict[str, Any]] = []
        if active_render_jobs:
            from services import storyboard_render as bridge

            for row in active_render_jobs:
                if not row.job_id:
                    continue
                try:
                    res = bridge.cancel_job(row.job_id)
                    row.state = res.get("state") or row.state
                    cancelled_jobs.append({"job_id": row.job_id, "state": row.state,
                                           "action": res.get("action")})
                except Exception:  # noqa: BLE001 — отмена проекта важнее статуса очереди
                    logger.warning("storyboard cancel: не удалось отменить job %s", row.job_id)
            db.commit()
        return {
            "ok": True,
            "idempotent": False,
            "project": _project_dict(project),
            "render_jobs_started": 0,
            "cancelled_render_jobs": cancelled_jobs,
            "message": "Проект отменён; запоздавшие результаты специалистов не запустят производство.",
        }
    finally:
        if own:
            db.close()


def get_project(
    project_id: str,
    *,
    revision: int | None = None,
    session: Any | None = None,
) -> dict[str, Any]:
    db, own = _session(session)
    try:
        project = _get_project(db, project_id)
        revs = (
            db.query(CinemaStoryboardRevision)
            .filter(CinemaStoryboardRevision.project_id == project_id)
            .order_by(CinemaStoryboardRevision.revision)
            .all()
        )
        current_row = None
        if project.current_revision is not None:
            current_row = next((r for r in revs if r.revision == project.current_revision), None)
        requested_row = None
        if revision is not None:
            requested_row = _get_revision_row(db, project_id, revision)
        target_row = requested_row or current_row
        doc = json.loads(target_row.storyboard_json) if target_row else None
        contributions = (
            db.query(CinemaStoryboardContribution)
            .filter(CinemaStoryboardContribution.project_id == project_id)
            .order_by(CinemaStoryboardContribution.created_at)
            .all()
        )
        contrib_out = [
            {
                "id": c.id,
                "role": c.role,
                "model": c.model,
                "mode": c.mode,
                "call_kind": c.call_kind,
                "status": c.status,
                "task_id": c.task_id,
                "duration_ms": c.duration_ms,
                "tokens_in": c.tokens_in,
                "tokens_out": c.tokens_out,
                "cost_usd": c.cost_usd,
                "error": c.error,
                "content_excerpt": (c.content_text or "")[:1200],
                "content_json": json.loads(c.content_json) if c.content_json else None,
            }
            for c in contributions
        ]
        pending = _pending_for(db, project_id)
        target_rev = requested_row.revision if requested_row else project.current_revision
        target_appr = _approval_for(db, project_id, target_rev) if target_rev else None
        target_final = _final_approval_for(db, project_id, target_rev) if target_rev else None
        render_jobs = _render_jobs_for_project(db, project_id, revision=target_rev if revision is not None else None)
        return {
            "ok": True,
            "project": _project_dict(project),
            "revisions": [
                {
                    **_revision_summary(r),
                    "approval": _approval_dict(_approval_for(db, project_id, r.revision))
                    if _approval_for(db, project_id, r.revision)
                    else None,
                    "is_current": r.revision == project.current_revision,
                }
                for r in revs
            ],
            "requested_revision": revision,
            "storyboard": doc,
            "approval": _approval_dict(target_appr) if target_appr else (_approval_dict(pending) if pending and revision is None else None),
            "final_approval": _final_approval_dict(target_final),
            "pending_approval": _approval_dict(pending) if pending else None,
            "contributions": contrib_out,
            "render_jobs": render_jobs,
            "team_budget": team_budget_status(project.active_task_id or project.created_by_task_id, session=db),
            "capabilities": {
                "schema_version": SCHEMA_VERSION,
                "render_available": True,
                "phase": "P6.3",
                "templates": ["orbit_storyboard (P6.2/P6.3)", "orbit (P5 technical only)"],
                "profiles": ["control", "draft", "preview", "final"],
                "final": {
                    "available": True,
                    "requires_separate_approval": True,
                    "requires_shown_draft": True,
                    "approval_format": FINAL_APPROVAL_FORMAT_HINT,
                    "approval_tool": "cinema_storyboard_approve_final",
                    "note": "final не запускается автоматически; нужно отдельное явное разрешение пользователя",
                },
            },
            "allowed_actions": _allowed_actions(project),
        }
    finally:
        if own:
            db.close()


def _allowed_actions(project: CinemaStoryboardProject) -> list[str]:
    if project.status == "cancelled":
        return []
    actions = ["cinema_storyboard_get", "cinema_storyboard_cancel"]
    if project.current_revision is None:
        actions.append("cinema_storyboard_save_revision")
    if project.status == "awaiting_approval":
        actions.extend(["cinema_storyboard_approve", "cinema_storyboard_revise_shot", "cinema_storyboard_publish_plan"])
    if project.status == "approved":
        actions.extend(["cinema_storyboard_revise_shot", "cinema_storyboard_publish_plan", "cinema_storyboard_enqueue_render"])
    if project.status == "review":
        actions.extend([
            "cinema_storyboard_revise_shot",
            "cinema_storyboard_approve_final",
            "cinema_storyboard_enqueue_render",
            "cinema_storyboard_publish_preview",
        ])
    if project.status == "rendering":
        actions.extend(["cinema_storyboard_get", "cinema_storyboard_publish_preview", "cinema_storyboard_cancel"])
    return actions


# ── Публикация плана в артефакты DSM ───────────────────────────────

def build_plan_markdown(doc: dict[str, Any], *, approval: dict[str, Any] | None = None, project_status: str = "") -> str:
    lines: list[str] = []
    lines.append(f"# Раскадровка · {doc['project_id']} · revision {doc['revision']}")
    lines.append("")
    lines.append(f"- **Статус:** `{project_status or 'unknown'}`")
    lines.append(f"- **Схема:** `{doc['schema_version']}`")
    lines.append(f"- **Хэш исполняемой части:** `{doc['storyboard_hash']}`")
    lines.append(f"- **Формат:** {doc['aspect_ratio']}, {doc['duration_ms'] / 1000:.1f} с")
    lines.append(f"- **Шаблон:** `{doc['template']}` v{doc['template_version']} (рендер через очередь Cinema: control/draft/preview; final — только по отдельному разрешению)")
    if approval:
        lines.append(f"- **Согласование:** `{approval.get('status')}` для revision {approval.get('revision')}")
    lines.append("")
    lines.append("## Сценарий")
    lines.append("")
    lines.append(f"**Логлайн:** {doc['logline']}")
    lines.append("")
    lines.append(f"**Визуальный замысел:** {doc['visual_intent']}")
    lines.append("")
    lines.append("## Таблица планов")
    lines.append("")
    lines.append("| # | shot_id | Время [start,end) | Длит. | Крупность | Камера (пресет → цель) | Движение | Свет | Склейка | Назначение |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for i, s in enumerate(doc["shots"], 1):
        cam = s["camera"]
        st, en = cam["start"], cam["end"]
        lines.append(
            "| {i} | `{sid}` | {start:.1f}–{end:.1f} с | {dur:.1f} с | {size} | `{preset}` → `{target}` | "
            "r {r1:.2f}→{r2:.2f} u, az {a1:.0f}°→{a2:.0f}°, el {e1:.0f}°→{e2:.0f}°, fov {f1:.0f}°→{f2:.0f}° ({easing}) | "
            "key {ki:.2f}, {kd:.0f}° | `{tr}` | {purpose} |".format(
                i=i,
                sid=s["shot_id"],
                start=s["start_ms"] / 1000,
                end=s["end_ms"] / 1000,
                dur=s["duration_ms"] / 1000,
                size=s["shot_size"],
                preset=cam["preset"],
                target=cam["target"],
                r1=st["radius_u"], r2=en["radius_u"],
                a1=st["azimuth_deg"], a2=en["azimuth_deg"],
                e1=st["elevation_deg"], e2=en["elevation_deg"],
                f1=st["fov_deg"], f2=en["fov_deg"],
                easing=cam["easing"],
                ki=s["lighting"]["key_intensity"],
                kd=s["lighting"]["key_direction_deg"],
                tr=s["transition"],
                purpose=str(s["purpose"]).replace("|", "/"),
            )
        )
    lines.append("")
    audio = doc["audio"]
    lines.append("## Звук")
    lines.append("")
    lines.append(
        f"- Пресет: `{audio['preset']}`; enabled={audio['enabled']}; seed={audio['seed']}; "
        f"fade-in={audio['fade_in_ms']} мс; fade-out={audio['fade_out_ms']} мс."
    )
    cuts = [s["end_ms"] for s in doc["shots"][:-1]]
    lines.append(
        "- Акценты выводятся из фактических склеек: " + (", ".join(f"{c / 1000:.1f} с" for c in cuts) if cuts else "нет") + "."
    )
    lines.append("")
    lines.append("## Вклад команды")
    lines.append("")
    for p in doc["provenance"]:
        toks = "null" if p.get("tokens_in") is None and p.get("tokens_out") is None else f"{p.get('tokens_in')}/{p.get('tokens_out')}"
        lines.append(
            f"- `{p['role']}` — модель `{p['model']}`, вызовов {p['contributions_count']}, "
            f"длительность {p['duration_ms']} мс, токены in/out {toks}, cost_usd={p.get('cost_usd')}"
        )
    lines.append("")
    lines.append("## Нерешённые ограничения")
    lines.append("")
    if doc.get("unresolved_constraints"):
        for c in doc["unresolved_constraints"]:
            alt = f" Альтернатива: {c['alternative']}." if c.get("alternative") else ""
            lines.append(f"- `{c['code']}`: {c['message']}.{alt}")
    else:
        lines.append("- нет")
    lines.append("")
    lines.append("## Границы P6.3")
    lines.append("")
    lines.append("- Контракт, версии, согласование, публикация плана и draft/preview через очередь Cinema доступны.")
    lines.append("- Final — только после отдельного явного разрешения пользователя на конкретную revision/hash и показанный draft; автоматически не запускается.")
    lines.append("- Старый `orbit` вместо раскадровки не используется.")
    return "\n".join(lines) + "\n"


def publish_plan(
    project_id: str,
    *,
    revision: int | None = None,
    task_id: str | None,
    session: Any | None = None,
) -> dict[str, Any]:
    from services import artifacts as artifacts_service

    if not task_id:
        raise StoryboardError("TASK_ID_REQUIRED", "Нужен task_id текущей задачи для публикации плана")
    db, own = _session(session)
    try:
        project = _get_project(db, project_id)
        if project.status in ("cancelled", "failed"):
            raise StoryboardError("PROJECT_NOT_ACTIVE", f"Проект {project_id} в состоянии {project.status}")
        row = _get_revision_row(db, project_id, revision)
        doc = json.loads(row.storyboard_json)
        appr = _approval_for(db, project_id, row.revision)
        approval_dict = _approval_dict(appr) if appr else None
        markdown = build_plan_markdown(doc, approval=approval_dict, project_status=project.status)
        meta = {
            "schema_version": SCHEMA_VERSION,
            "project_id": project_id,
            "revision": row.revision,
            "storyboard_hash": row.storyboard_hash,
            "kind": "storyboard_plan",
        }
        plan_art = artifacts_service.publish(
            db,
            task_id=task_id,
            kind="plan",
            title=f"Раскадровка {project_id} · rev {row.revision}",
            content=markdown,
            mime="text/markdown",
            origin="agent:cinema",
            meta=meta,
            ref_type="cinema_storyboard",
            ref_id=f"{project_id}:{row.revision}",
        )
        json_bytes = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
        json_art = artifacts_service.save_file(
            db,
            task_id=task_id,
            filename=f"storyboard-{project_id}-r{row.revision}.json",
            data=json_bytes,
            kind="file",
            title=f"Раскадровка {project_id} · rev {row.revision} (JSON)",
            mime="application/json",
            origin="agent:cinema",
            meta=meta,
            ref_type="cinema_storyboard",
            ref_id=f"{project_id}:{row.revision}",
        )
        return {
            "ok": True,
            "project_id": project_id,
            "revision": row.revision,
            "storyboard_hash": row.storyboard_hash,
            "status": project.status,
            "artifacts": [
                {
                    "artifact_id": plan_art.id,
                    "kind": plan_art.kind,
                    "title": plan_art.title,
                    "mime": plan_art.mime,
                    "size_bytes": plan_art.size_bytes,
                    "content_url": f"/artifacts/{plan_art.id}/content",
                },
                {
                    "artifact_id": json_art.id,
                    "kind": json_art.kind,
                    "title": json_art.title,
                    "mime": json_art.mime,
                    "size_bytes": json_art.size_bytes,
                    "content_url": f"/artifacts/{json_art.id}/content",
                },
            ],
            "plan_markdown": markdown,
            "render_available": False,
        }
    finally:
        if own:
            db.close()
