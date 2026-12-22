"""P6.5: три варианта раскадровки, дешёвые control-кадры, критик по изображениям.

Один цикл без повторов:
  1) сильный режиссёр делает 3 раскадровки с разной драматургией;
  2) каждая проходит контракт и жёсткие гейты P6.4;
  3) для каждой рендерятся control-кадры (начало/середина/конец каждого плана);
  4) критик получает ТОЛЬКО бриф и реальные изображения (контактные листы 3×3),
     выбирает один вариант и называет слабое место;
  5) пользователь видит все три и может выбрать другой.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx
import yaml
from PIL import Image, ImageDraw

from database import SessionLocal
from models import (
    AgentTask,
    Artifact,
    CinemaStoryboardProject,
    CinemaStoryboardRevision,
    CinemaStoryboardVariant,
    CinemaStoryboardVariantSet,
)
from services import artifacts as artifacts_service
from services import storyboard as sb
from services import storyboard_quality as quality
from services import storyboard_render as bridge

logger = logging.getLogger("contextus.storyboard_variants")

BACKEND_DIR = Path(__file__).resolve().parent.parent
MODELS_PATH = BACKEND_DIR / "config" / "models.yaml"
AGENT_CONFIGS_PATH = BACKEND_DIR / "config" / "agent_configs.json"
ROLES_DIR = BACKEND_DIR / "roles"

VARIANT_COUNT = 3
VARIANT_SHOT_COUNT = 3
CONTROL_FPS = 6
MAX_CONTROL_FRAMES = 9
CRITIC_MAX_IMAGE_DIM = 960
DEFAULT_CONTROL_TIMEOUT_S = float(os.getenv("P65_CONTROL_TIMEOUT_S", "240"))
DEFAULT_LLM_TIMEOUT_S = float(os.getenv("P65_LLM_TIMEOUT_S", "600"))

_DEFAULT_BASE_URLS = {
    "ollama": "http://localhost:11434",
    "ollama_vision": "http://host.docker.internal:11435",
    "deepseek": "https://api.deepseek.com",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
}
_APPROX_USD_PER_1M = {
    "deepseek-chat": (float(os.getenv("P65_DEEPSEEK_IN_USD_PER_1M", "0.27")),
                      float(os.getenv("P65_DEEPSEEK_OUT_USD_PER_1M", "1.10"))),
    "deepseek-reasoner": (float(os.getenv("P65_DEEPSEEK_REASONER_IN_USD_PER_1M", "0.55")),
                           float(os.getenv("P65_DEEPSEEK_REASONER_OUT_USD_PER_1M", "2.19"))),
}


# ── Модели и вызовы LLM ───────────────────────────────────────────

def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_yaml(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def resolve_model_for_role(role: str, complexity: str = "heavy", model_override: str | None = None) -> dict[str, Any]:
    """Найти параметры сильной модели для роли из models.yaml + agent_configs.json.

    Не зависит от discover_availability: P6.5 вызывает модель напрямую, а доступность
    проверяется реальным запросом. Это позволяет использовать локальную vision-модель
    через отдельный OLLAMA_VISION_URL, не смешивая её с общей Ollama.
    """
    models_doc = _load_yaml(MODELS_PATH)
    configs = _load_json(AGENT_CONFIGS_PATH)
    models = models_doc.get("models") or {}
    providers = models_doc.get("providers") or {}
    candidates: list[str] = []
    if model_override:
        candidates.append(model_override)
    role_conf = (configs.get(role) or {})
    mode_conf = role_conf.get(complexity) or role_conf.get("heavy") or role_conf.get("light") or {}
    if isinstance(mode_conf, dict):
        candidates.extend(str(x) for x in (mode_conf.get("models") or []))
    if not candidates:
        candidates.extend((models_doc.get("routing", {}).get(role, {}) or {}).get("chain", []))
    for name in candidates:
        cfg = models.get(name)
        if not isinstance(cfg, dict):
            continue
        provider_name = str(cfg.get("provider") or "")
        provider_cfg = providers.get(provider_name) or {}
        provider_type = str(provider_cfg.get("type") or "")
        key_env = provider_cfg.get("api_key_env")
        api_key = os.getenv(key_env, "") if key_env else ""
        if provider_type == "openai" and not api_key:
            continue
        base_env = provider_cfg.get("base_url_env")
        base_url = (
            (os.getenv(base_env, "") if base_env else "")
            or str(provider_cfg.get("base_url") or "")
            or _DEFAULT_BASE_URLS.get(provider_name, "")
        ).rstrip("/")
        if not base_url:
            continue
        return {
            "name": name,
            "model_id": str(cfg.get("model_id") or name),
            "provider_name": provider_name,
            "provider_type": provider_type,
            "base_url": base_url,
            "api_key": api_key,
            "supports_vision": bool(cfg.get("supports_vision")),
            "supports_tools": bool(cfg.get("supports_tools")),
            "context_window": int(cfg.get("context_window") or 32768),
        }
    raise sb.StoryboardError(
        "P65_MODEL_UNAVAILABLE",
        f"Не найдена доступная модель для роли {role} ({complexity})",
        details={"role": role, "complexity": complexity, "candidates": candidates},
    )


def _estimate_cost_usd(model_name: str, tokens_in: int | None, tokens_out: int | None, provider_type: str) -> float | None:
    if provider_type == "ollama":
        return 0.0
    prices = _APPROX_USD_PER_1M.get(model_name)
    if not prices:
        return None
    inp, out = prices
    return round(((tokens_in or 0) * inp + (tokens_out or 0) * out) / 1_000_000.0, 6)


async def call_chat_model(
    model_cfg: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    timeout_s: float = DEFAULT_LLM_TIMEOUT_S,
) -> dict[str, Any]:
    """Прямой вызов выбранной модели (text или vision) без агентного цикла."""
    provider_type = model_cfg["provider_type"]
    started = time.perf_counter()
    if provider_type == "ollama":
        payload: dict[str, Any] = {
            "model": model_cfg["model_id"],
            "messages": messages,
            "stream": False,
            "options": {"num_ctx": min(int(model_cfg.get("context_window") or 32768), 32768)},
        }
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.post(f"{model_cfg['base_url']}/api/chat", json=payload)
            resp.raise_for_status()
            data = resp.json()
        text = str((data.get("message") or {}).get("content") or "")
        tokens_in = data.get("prompt_eval_count")
        tokens_out = data.get("eval_count")
    elif provider_type == "openai":
        payload = {
            "model": model_cfg["model_id"],
            "messages": messages,
            "stream": False,
        }
        headers = {
            "Authorization": f"Bearer {model_cfg['api_key']}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.post(f"{model_cfg['base_url']}/chat/completions", json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        text = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        usage = data.get("usage") or {}
        tokens_in = usage.get("prompt_tokens")
        tokens_out = usage.get("completion_tokens")
    elif provider_type == "anthropic":
        system_text = "\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "system")
        filtered = [m for m in messages if m.get("role") != "system"]
        payload = {
            "model": model_cfg["model_id"],
            "max_tokens": 4096,
            "messages": filtered,
        }
        if system_text:
            payload["system"] = system_text.strip()
        headers = {
            "x-api-key": model_cfg["api_key"],
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.post("https://api.anthropic.com/v1/messages", json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        text = "".join(str(b.get("text") or "") for b in data.get("content") or [] if b.get("type") == "text")
        usage = data.get("usage") or {}
        tokens_in = usage.get("input_tokens")
        tokens_out = usage.get("output_tokens")
    else:
        raise sb.StoryboardError("P65_MODEL_PROVIDER_UNSUPPORTED", f"Провайдер {provider_type} не поддержан P6.5")
    return {
        "text": text,
        "model": model_cfg["name"],
        "provider": provider_type,
        "duration_ms": int((time.perf_counter() - started) * 1000),
        "tokens_in": int(tokens_in) if isinstance(tokens_in, int) else None,
        "tokens_out": int(tokens_out) if isinstance(tokens_out, int) else None,
        "cost_usd": _estimate_cost_usd(model_cfg["name"], tokens_in, tokens_out, provider_type),
        "raw": data,
    }


# ── Изображения для критика ────────────────────────────────────────

def _jpeg_for_critic(data: bytes, *, max_dim: int = CRITIC_MAX_IMAGE_DIM) -> tuple[bytes, str]:
    with Image.open(io.BytesIO(data)) as im:
        im.load()
        img = im.convert("RGB")
        if max(img.size) > max_dim:
            img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=82, optimize=True)
        return buf.getvalue(), "image/jpeg"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def build_critic_messages(
    model_cfg: dict[str, Any],
    brief: str,
    critic_system_prompt: str,
    variant_images: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Собрать сообщения критика с РЕАЛЬНЫМИ изображениями (не текстовыми описаниями).

    variant_images: [{variant_index, title?, data: bytes, mime?}] — по одному контактному
    листу 3×3 на вариант. Возвращает (messages, payload_meta).
    """
    if not model_cfg.get("supports_vision"):
        raise sb.StoryboardError(
            "CRITIC_VISION_REQUIRED",
            "Модель критика не поддерживает vision: нельзя подменять картинки текстовыми описаниями",
            details={"model": model_cfg.get("name"), "provider": model_cfg.get("provider_type")},
        )
    if not variant_images:
        raise sb.StoryboardError("CRITIC_VISION_REQUIRED", "Критику не переданы контрольные кадры")
    images_meta: list[dict[str, Any]] = []
    prepared: list[dict[str, Any]] = []
    for item in variant_images:
        raw = item.get("data") or b""
        if not raw:
            raise sb.StoryboardError("CRITIC_VISION_REQUIRED", f"Пустые байты изображения варианта {item.get('variant_index')}")
        jpg, mime = _jpeg_for_critic(raw)
        prepared.append({**item, "data": jpg, "mime": mime})
        images_meta.append({
            "variant_index": item.get("variant_index"),
            "mime": mime,
            "bytes": len(jpg),
            "sha256": hashlib.sha256(jpg).hexdigest(),
            "source_sha256": hashlib.sha256(raw).hexdigest(),
        })
    text_parts = [
        f"БРИФ ПОЛЬЗОВАТЕЛЯ:\n{brief.strip()}",
        "",
        "Ниже — три контактных листа контрольных кадров, по одному на вариант.",
        "Каждый лист — сетка 3×3: строки — планы 1..3, столбцы — начало / середина / конец плана.",
        "Пояснений режиссёра, логлайнов и purpose нет — оценивай только изображения и бриф.",
    ]
    for item in prepared:
        text_parts.append(f"\nВариант {item.get('variant_index')} — контактный лист контрольных кадров (изображение {item.get('variant_index')} из {len(prepared)}).")
    text = "\n".join(text_parts)
    provider_type = model_cfg["provider_type"]
    if provider_type == "ollama":
        user_msg: dict[str, Any] = {
            "role": "user",
            "content": text,
            "images": [_b64(item["data"]) for item in prepared],
        }
        messages = [
            {"role": "system", "content": critic_system_prompt},
            user_msg,
        ]
    elif provider_type == "openai":
        content: list[dict[str, Any]] = [{"type": "text", "text": text}]
        for item in prepared:
            content.append({
                "type": "image_url",
                "image_url": {"url": f"data:{item['mime']};base64,{_b64(item['data'])}"},
            })
        messages = [
            {"role": "system", "content": critic_system_prompt},
            {"role": "user", "content": content},
        ]
    elif provider_type == "anthropic":
        content = [{"type": "text", "text": text}]
        for item in prepared:
            content.append({
                "type": "image",
                "source": {"type": "base64", "media_type": item["mime"], "data": _b64(item["data"])},
            })
        messages = [
            {"role": "system", "content": critic_system_prompt},
            {"role": "user", "content": content},
        ]
    else:
        raise sb.StoryboardError("CRITIC_VISION_REQUIRED", f"Провайдер {provider_type} не умеет vision-сообщения")
    meta = verify_critic_payload(messages, expected_images=len(prepared))
    meta["images"] = images_meta
    return messages, meta


def verify_critic_payload(messages: list[dict[str, Any]], *, expected_images: int | None = None) -> dict[str, Any]:
    """Кодовая проверка: в сообщениях критика реально есть base64 изображения."""
    b64_items: list[tuple[str, str]] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        if isinstance(m.get("images"), list):
            for item in m["images"]:
                if isinstance(item, str) and item:
                    b64_items.append((item, "image/jpeg"))
        content = m.get("content")
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "image_url":
                    url = str(((part.get("image_url") or {}).get("url")) or "")
                    if url.startswith("data:") and ";base64," in url:
                        head, data = url.split(";base64,", 1)
                        b64_items.append((data, head[5:] or "image/jpeg"))
                elif part.get("type") == "image":
                    source = part.get("source") or {}
                    if source.get("type") == "base64" and source.get("data"):
                        b64_items.append((str(source["data"]), str(source.get("media_type") or "image/jpeg")))
    if not b64_items:
        raise sb.StoryboardError(
            "CRITIC_VISION_PAYLOAD_MISSING",
            "В сообщении критика нет изображений — текстовое описание вместо кадров запрещено",
        )
    if expected_images is not None and len(b64_items) != expected_images:
        raise sb.StoryboardError(
            "CRITIC_VISION_PAYLOAD_INVALID",
            f"Ожидалось {expected_images} изображений, собрано {len(b64_items)}",
        )
    total_bytes = 0
    hashes: list[str] = []
    for b64_data, _mime in b64_items:
        try:
            raw = base64.b64decode(b64_data, validate=False)
        except Exception as exc:  # noqa: BLE001
            raise sb.StoryboardError("CRITIC_VISION_PAYLOAD_INVALID", f"Битый base64 изображения: {exc}") from exc
        if len(raw) < 32 or not (raw[:2] == b"\xff\xd8" or raw[:8] == b"\x89PNG\r\n\x1a\n"):
            raise sb.StoryboardError("CRITIC_VISION_PAYLOAD_INVALID", "Изображение критика не похоже на JPEG/PNG")
        total_bytes += len(raw)
        hashes.append(hashlib.sha256(raw).hexdigest())
    return {
        "image_count": len(b64_items),
        "image_bytes_total": total_bytes,
        "image_sha256": hashes,
        "verified": True,
    }


# ── Разбор JSON и подготовка вариантов ─────────────────────────────

def _strip_markdown_json(text: str) -> str:
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"\s*```$", "", raw)
    return raw.strip()


def _extract_json(text: str) -> Any:
    raw = _strip_markdown_json(text)
    try:
        return json.loads(raw)
    except Exception:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end != -1 and end > start:
        return json.loads(raw[start:end + 1])
    raise ValueError("JSON не найден в ответе модели")


def _role_prompt(role: str) -> str:
    path = ROLES_DIR / f"{role}.yaml"
    if not path.is_file():
        return ""
    return str(_load_yaml(path).get("system_instruction") or "")


def _variant_director_prompt(brief: str, count: int = VARIANT_COUNT) -> list[dict[str, str]]:
    base = _role_prompt("cinema_creative_director")
    extra = (
        f"\n\nРЕЖИМ P6.5 — ТРИ ВАРИАНТА. Сделай РОВНО {count} разных раскадровки для одного брифа. "
        "ИНСТРУМЕНТЫ НЕДОСТУПНЫ: не вызывай capabilities и никакие MCP-инструменты, не пиши «вызываю», "
        "«ждите» или планы действий — нужные разрешённые значения уже даны ниже. "
        "Твой ответ — сразу ГОТОВЫЙ JSON-объект с тремя вариантами. "
        "Главное требование: разная ДРАМАТУРГИЯ, а не только другие цифры камеры. "
        "У каждого варианта свой заголовок и своё драматургическое решение: разные повороты смысла, "
        "порядок раскрытия, роль финала, ритм и причина смены планов. "
        f"Каждый вариант — РОВНО {VARIANT_SHOT_COUNT} плана (start/mid/end каждого плана будут "
        "отрендерены как контрольные кадры), сумма duration_ms ровно 15000, кратно 500, "
        "каждый duration_ms 1500..9000.\n"
        "РАЗРЕШЁННЫЕ ЗНАЧЕНИЯ (capabilities):\n"
        "- shot_size: extreme_close_up | close_up | medium | wide | extreme_wide;\n"
        "- camera.preset: static | dolly | arc; target: satellite_detail | satellite_core | earth_limb;\n"
        "- camera.start/end: radius_u 2.0..12.0, azimuth_deg -180..180, elevation_deg -60..60, fov_deg 25..70;\n"
        "- easing: linear | smoothstep; transition: cut; lighting.key_intensity 0.4..1.6, key_direction_deg 0..360;\n"
        "- audio: {\"enabled\": true, \"preset\": \"orbit_ambient_v1\", \"seed\": <0..2147483647>, \"fade_in_ms\": 300, \"fade_out_ms\": 500}.\n"
        "Каждый вариант обязан пройти жёсткие гейты:\n"
        "- dolly: относительное изменение radius_u >= 20% (и |Δradius| >= 0.25); azimuth/elevation/fov не меняются;\n"
        "- arc: |Δazimuth| >= 20°, radius/elevation/fov не меняются;\n"
        "- static: start == end;\n"
        "- соседние планы не используют одно и то же движение (dolly_in/dolly_out/arc/static);\n"
        "- не более одного static-плана; key_intensity >= 0.5;\n"
        "- purposes планов осмысленные, shot_id уникален в пределах варианта, transition=\"cut\".\n"
        "В purpose каждого плана опиши действие и изменение от начала к концу плана.\n"
        "Ответ — строго JSON без markdown и без текста вокруг:\n"
        "{\n  \"variants\": [\n    {\n      \"variant_index\": 1,\n"
        "      \"title\": \"краткое название варианта\",\n"
        "      \"dramaturgy\": \"чем этот вариант отличается по драматургии\",\n"
        "      \"logline\": \"одно предложение\",\n"
        "      \"visual_intent\": \"визуальное намерение\",\n"
        "      \"shots\": [\n        {\"shot_id\": \"...\", \"purpose\": \"действие и его изменение\", \"duration_ms\": 5000,\n"
        "         \"shot_size\": \"close_up\", \"camera\": {\"preset\": \"dolly\", \"target\": \"satellite_core\",\n"
        "           \"start\": {\"radius_u\": 4.0, \"azimuth_deg\": -20, \"elevation_deg\": 12, \"fov_deg\": 38},\n"
        "           \"end\": {\"radius_u\": 3.0, \"azimuth_deg\": -20, \"elevation_deg\": 12, \"fov_deg\": 38},\n"
        "           \"easing\": \"smoothstep\"},\n"
        "         \"lighting\": {\"key_intensity\": 1.0, \"key_direction_deg\": 35}, \"transition\": \"cut\"}\n"
        "      ],\n"
        "      \"audio\": {\"enabled\": true, \"preset\": \"orbit_ambient_v1\", \"seed\": 22, \"fade_in_ms\": 300, \"fade_out_ms\": 500},\n"
        "      \"unresolved_constraints\": []\n    }\n  ]\n}"
    )
    return [
        {"role": "system", "content": base + extra},
        {"role": "user", "content": f"БРИФ ПОЛЬЗОВАТЕЛЯ:\n{brief.strip()}"},
    ]


def _normalize_variant_input(raw: dict[str, Any], index: int) -> dict[str, Any]:
    """Привести ответ режиссёра к input-контракту, не выдумывая содержание планов."""
    if not isinstance(raw, dict):
        raise sb.StoryboardError("VARIANT_PAYLOAD_INVALID", f"Вариант {index}: ожидался объект")
    title = str(raw.get("title") or f"Вариант {index}").strip()
    dramaturgy = str(raw.get("dramaturgy") or "").strip()
    if not dramaturgy:
        raise sb.StoryboardError("VARIANT_DRAMATURGY_REQUIRED", f"Вариант {index}: не задана драматургия")
    logline = str(raw.get("logline") or title).strip()
    visual_intent = str(raw.get("visual_intent") or dramaturgy).strip()
    shots = raw.get("shots")
    if not isinstance(shots, list):
        raise sb.StoryboardError("VARIANT_PAYLOAD_INVALID", f"Вариант {index}: shots должен быть массивом")
    audio = raw.get("audio")
    if not isinstance(audio, dict):
        audio = {
            "enabled": True,
            "preset": "orbit_ambient_v1",
            "seed": 2200 + index,
            "fade_in_ms": 300,
            "fade_out_ms": 500,
        }
    unresolved = raw.get("unresolved_constraints")
    if not isinstance(unresolved, list):
        unresolved = []
    return {
        "variant_index": index,
        "title": title[:255],
        "dramaturgy": dramaturgy,
        "logline": logline,
        "visual_intent": visual_intent,
        "shots": shots,
        "audio": audio,
        "unresolved_constraints": unresolved,
    }


def _validate_and_build_variant(
    *,
    project_id: str,
    revision: int,
    brief_obj: dict[str, Any],
    provenance: list[dict[str, Any]],
    variant: dict[str, Any],
    policy: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    index = int(variant["variant_index"])
    if len(variant["shots"]) != VARIANT_SHOT_COUNT:
        raise sb.StoryboardError(
            "VARIANT_REQUIRES_THREE_SHOTS",
            f"Вариант {index}: для P6.5 нужно ровно {VARIANT_SHOT_COUNT} плана, "
            f"чтобы отрендерить начало/середину/конец каждого плана",
            details={"variant_index": index, "shots": len(variant["shots"])},
        )
    payload = sb.validate_input_payload(
        logline=variant["logline"],
        visual_intent=variant["visual_intent"],
        shots=variant["shots"],
        audio=variant["audio"],
        unresolved_constraints=variant["unresolved_constraints"],
    )
    quality_eval = quality.evaluate_storyboard_quality(payload["shots"], policy=policy)
    if not quality_eval["ok"]:
        raise sb.StoryboardError(
            "VARIANT_GATE_FAILED",
            f"Вариант {index} ({variant['title']}) не прошёл гейты качества",
            details={"variant_index": index, "errors": quality_eval["errors"], "metrics": quality_eval["metrics"]},
        )
    doc = sb.build_document(
        project_id=project_id,
        revision=revision,
        brief=brief_obj,
        provenance=provenance,
        logline=payload["logline"],
        visual_intent=payload["visual_intent"],
        shots=payload["shots"],
        audio=payload["audio"],
        unresolved_constraints=payload["unresolved_constraints"],
    )
    return doc, quality_eval["metrics"]


# ── Вспомогательные DB/артефакты ───────────────────────────────────

def _loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except Exception:  # noqa: BLE001
        return default


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _artifact_url(artifact_id: str) -> str:
    return f"/api/artifacts/{artifact_id}/content"


def _artifact_row_dict(row: Artifact) -> dict[str, Any]:
    return {
        "artifact_id": row.id,
        "title": row.title,
        "mime": row.mime,
        "size_bytes": row.size_bytes,
        "url": _artifact_url(row.id),
    }


def _read_artifact_bytes(db, artifact_id: str) -> bytes:
    row = db.query(Artifact).filter(Artifact.id == artifact_id).first()
    if row is None:
        raise sb.StoryboardError("VARIANT_ARTIFACT_MISSING", f"Артефакт {artifact_id} не найден")
    try:
        return artifacts_service.safe_disk_path(row).read_bytes()
    except Exception as exc:  # noqa: BLE001
        raise sb.StoryboardError("VARIANT_ARTIFACT_MISSING", f"Не удалось прочитать артефакт {artifact_id}: {exc}") from exc


def _desired_frames(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Ровно начало/середина/конец каждого плана (3×3 = 9 кадров)."""
    ranges = sb.frame_ranges(doc.get("shots") or [], CONTROL_FPS)
    items: list[dict[str, Any]] = []
    for shot_index, rng in enumerate(ranges):
        first = int(rng["first_frame"])
        last = int(rng["last_frame"])
        mid = (first + last) // 2
        for phase, label, frame in (
            ("start", "Начало плана", first),
            ("middle", "Середина плана", mid),
            ("end", "К концу плана", last),
        ):
            items.append({
                "shot_id": rng["shot_id"],
                "shot_index": shot_index + 1,
                "phase": phase,
                "phase_label": label,
                "frame": frame,
                "time_s": round((frame - 1) / CONTROL_FPS, 3),
            })
    # Уникальные кадры по порядку; для 3 планов их ровно 9.
    unique: dict[int, dict[str, Any]] = {}
    for item in items:
        unique.setdefault(int(item["frame"]), item)
    return [unique[f] for f in sorted(unique)]


def _make_variant_contact_sheet(
    db,
    *,
    task_id: str,
    set_id: str,
    variant_row: CinemaStoryboardVariant,
    frames: list[dict[str, Any]],
) -> dict[str, Any]:
    """Собрать контактный лист 3×3 строго в порядке план × (start/middle/end)."""
    cell_w, cell_h = 480, 270
    header_h = 34
    sheet = Image.new("RGB", (cell_w * 3, header_h + cell_h * 3), (12, 14, 20))
    draw = ImageDraw.Draw(sheet)
    draw.text((10, 10), f"P6.5 variant {variant_row.variant_index}", fill=(255, 255, 255))
    by_phase = {(f["shot_id"], f["phase"]): f for f in frames}
    shots = sorted({f["shot_index"] for f in frames})
    for row, shot_index in enumerate(shots):
        for col, phase in enumerate(("start", "middle", "end")):
            sid = next((f["shot_id"] for f in frames if f["shot_index"] == shot_index), "")
            item = by_phase.get((sid, phase))
            x = col * cell_w
            y = header_h + row * cell_h
            if item:
                raw = _read_artifact_bytes(db, item["artifact_id"])
                with Image.open(io.BytesIO(raw)) as im:
                    img = im.convert("RGB").resize((cell_w, cell_h), Image.Resampling.LANCZOS)
                    sheet.paste(img, (x, y))
                label = f"shot {shot_index} | {phase} | frame {item['frame']}"
            else:
                label = f"shot {shot_index} | {phase} | missing"
            draw.rectangle([x + 4, y + 4, x + 10 + 7 * len(label), y + 24], fill=(0, 0, 0))
            draw.text((x + 8, y + 7), label, fill=(255, 255, 255))
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=88, optimize=True)
    row = artifacts_service.save_file(
        db,
        task_id=task_id,
        filename=f"p65-{set_id}-v{variant_row.variant_index}-contact-sheet.jpg",
        data=buf.getvalue(),
        kind="image",
        title=f"P6.5 вариант {variant_row.variant_index}: {variant_row.title} — начало/середина/конец",
        mime="image/jpeg",
        origin="agent:cinema",
        meta={
            "role": "variant_contact_sheet",
            "set_id": set_id,
            "variant_id": variant_row.id,
            "variant_index": variant_row.variant_index,
            "storyboard_hash": variant_row.storyboard_hash,
            "layout": "3x3 shots x start/middle/end",
        },
    )
    return _artifact_row_dict(row)


def _publish_control_variant(
    db,
    *,
    task_id: str,
    project_id: str,
    set_id: str,
    variant_row: CinemaStoryboardVariant,
    doc: dict[str, Any],
    job_id: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    desired = _desired_frames(doc)
    published = bridge.publish_preview(
        job_id,
        task_id=task_id,
        project_id=project_id,
        revision=variant_row.variant_index,
        storyboard_hash=variant_row.storyboard_hash,
        frames=[int(x["frame"]) for x in desired],
        include_video=False,
        title=f"P6.5 вариант {variant_row.variant_index}",
        dedup=False,
    )
    artifacts = list(published.get("artifacts") or [])
    by_frame: dict[int, dict[str, Any]] = {}
    for artifact in artifacts:
        row = db.query(Artifact).filter(Artifact.id == artifact.get("artifact_id")).first()
        if row is None:
            continue
        meta = _loads(row.meta, {}) if isinstance(getattr(row, "meta", None), str) else {}
        if meta.get("role") == "control_frame" and meta.get("frame") is not None:
            by_frame[int(meta["frame"])] = _artifact_row_dict(row)
    frames: list[dict[str, Any]] = []
    for item in desired:
        art = by_frame.get(int(item["frame"]))
        if art is None:
            continue
        frames.append({
            **item,
            "artifact_id": art["artifact_id"],
            "url": art["url"],
            "title": art["title"],
            "mime": art["mime"],
            "size_bytes": art["size_bytes"],
        })
    if len(frames) != len(desired):
        raise sb.StoryboardError(
            "VARIANT_CONTROL_FRAMES_MISSING",
            f"Вариант {variant_row.variant_index}: опубликовано {len(frames)} из {len(desired)} контрольных кадров",
        )
    contact = _make_variant_contact_sheet(
        db, task_id=task_id, set_id=set_id, variant_row=variant_row, frames=frames,
    )
    return frames, contact


# ── Критик ─────────────────────────────────────────────────────────

def parse_critic_response(text: str) -> dict[str, Any]:
    try:
        data = _extract_json(text)
    except Exception as exc:  # noqa: BLE001
        raise sb.StoryboardError("CRITIC_RESPONSE_INVALID", f"Критик вернул не JSON: {exc}", details={"raw": str(text)[:1000]}) from exc
    if not isinstance(data, dict):
        raise sb.StoryboardError("CRITIC_RESPONSE_INVALID", "Ответ критика должен быть JSON-объектом")
    try:
        selected = int(data.get("selected_variant"))
    except (TypeError, ValueError) as exc:
        raise sb.StoryboardError("CRITIC_RESPONSE_INVALID", "selected_variant должен быть числом 1..3") from exc
    if selected not in (1, 2, 3):
        raise sb.StoryboardError("CRITIC_RESPONSE_INVALID", f"selected_variant вне диапазона: {selected}")
    weak_spot = str(data.get("weak_spot") or "").strip()
    if not weak_spot:
        raise sb.StoryboardError("CRITIC_RESPONSE_INVALID", "Критик не назвал слабое место")
    return {"selected_variant": selected, "weak_spot": weak_spot}


# ── Основной цикл P6.5 ─────────────────────────────────────────────

async def create_variant_set(
    project_id: str,
    *,
    task_id: str | None = None,
    conversation_id: str | None = None,
    brief: str | None = None,
    variants_payload: list[dict[str, Any]] | None = None,
    llm_call: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    control_timeout_s: float | None = None,
    user_policy: dict[str, Any] | None = None,
    session: Any | None = None,
) -> dict[str, Any]:
    """Полный P6.5-цикл: 3 варианта → control-кадры → критик. Ровно одна итерация."""
    db = session or SessionLocal()
    own_db = session is None
    call_llm = llm_call or call_chat_model
    started = time.perf_counter()
    timings: dict[str, Any] = {}
    cost: dict[str, Any] = {"director": None, "critic": None}
    set_row: CinemaStoryboardVariantSet | None = None
    try:
        sb.ensure_tables()
        project = db.query(CinemaStoryboardProject).filter(CinemaStoryboardProject.id == project_id).first()
        if project is None:
            raise sb.StoryboardError("PROJECT_NOT_FOUND", f"Проект {project_id} не найден")
        task_id = task_id or project.created_by_task_id or project.active_task_id
        brief_text = " ".join((brief or project.normalized_brief or project.original_request or "").split())
        if not brief_text:
            raise sb.StoryboardError("BRIEF_REQUIRED", "Не найден бриф для P6.5")
        if task_id and db.query(AgentTask.id).filter(AgentTask.id == task_id).first() is None:
            raise sb.StoryboardError("TASK_ID_REQUIRED", "Для публикации control-кадров нужна существующая задача-владелец")
        set_id = f"svs_{uuid.uuid4().hex[:12]}"
        set_row = CinemaStoryboardVariantSet(
            id=set_id,
            project_id=project.id,
            task_id=task_id,
            conversation_id=conversation_id,
            brief=brief_text,
            status="planning",
        )
        db.add(set_row)
        db.commit()

        # 1) Режиссёр: 3 варианта (одна итерация, без циклов)
        director_model = resolve_model_for_role("cinema_creative_director", "heavy")
        t_director = time.perf_counter()
        if variants_payload is not None:
            raw_variants = list(variants_payload)
            director_usage = {
                "text": "", "model": "provided_payload", "provider": "test",
                "duration_ms": 0, "tokens_in": None, "tokens_out": None, "cost_usd": 0.0,
            }
        else:
            messages = _variant_director_prompt(brief_text, VARIANT_COUNT)
            director_usage = await call_llm(director_model, messages)
            parsed = _extract_json(director_usage.get("text") or "")
            raw_variants = parsed.get("variants") if isinstance(parsed, dict) else parsed
            if not isinstance(raw_variants, list):
                raise sb.StoryboardError("VARIANT_RESPONSE_INVALID", "Режиссёр не вернул список variants")
        if len(raw_variants) != VARIANT_COUNT:
            raise sb.StoryboardError(
                "VARIANT_COUNT_INVALID",
                f"P6.5 требует ровно {VARIANT_COUNT} варианта, получено {len(raw_variants)}",
                details={"count": len(raw_variants)},
            )
        timings["director_s"] = round(time.perf_counter() - t_director, 3)
        cost["director"] = {
            "model": director_usage.get("model"),
            "duration_ms": director_usage.get("duration_ms"),
            "tokens_in": director_usage.get("tokens_in"),
            "tokens_out": director_usage.get("tokens_out"),
            "cost_usd": director_usage.get("cost_usd"),
        }

        policy_overrides = (user_policy or {}).get("overrides") if isinstance(user_policy, dict) else None
        if policy_overrides is None:
            policy_overrides = sb._load_user_policy(db, project.id).get("overrides") or {}
        brief_obj = {
            "original_request": project.original_request or brief_text,
            "normalized_brief": brief_text,
        }
        provenance = [{
            "role": "cinema_creative_director",
            "model": director_usage.get("model") or director_model.get("name") or "unknown",
            "task_id": task_id,
            "duration_ms": int(director_usage.get("duration_ms") or 0),
            "tokens_in": director_usage.get("tokens_in"),
            "tokens_out": director_usage.get("tokens_out"),
            "cost_usd": director_usage.get("cost_usd"),
            "contributions_count": 1,
        }]
        variants: list[dict[str, Any]] = []
        seen_dramaturgy: set[str] = set()
        for idx, raw in enumerate(raw_variants, start=1):
            normalized = _normalize_variant_input(raw, idx)
            dr_key = normalized["dramaturgy"].strip().lower()
            if dr_key in seen_dramaturgy:
                raise sb.StoryboardError(
                    "VARIANT_DRAMATURGY_NOT_DISTINCT",
                    f"Вариант {idx}: драматургия повторяет другой вариант",
                    details={"dramaturgy": normalized["dramaturgy"]},
                )
            seen_dramaturgy.add(dr_key)
            # разные варианты должны отличаться не только цифрами камеры:
            # требуем разные заголовки/драматургию и разные последовательности shot_id или purpose
            doc, metrics = _validate_and_build_variant(
                project_id=project.id,
                revision=idx,
                brief_obj=brief_obj,
                provenance=provenance,
                variant=normalized,
                policy=policy_overrides,
            )
            row = CinemaStoryboardVariant(
                set_id=set_id,
                variant_index=idx,
                title=normalized["title"],
                dramaturgy=normalized["dramaturgy"],
                logline=normalized["logline"],
                visual_intent=normalized["visual_intent"],
                storyboard_json=json.dumps(doc, ensure_ascii=False, indent=2),
                storyboard_hash=doc["storyboard_hash"],
                metrics_json=_dumps(metrics),
                status="draft",
            )
            db.add(row)
            variants.append({"row": row, "doc": doc})
        db.commit()
        # Дополнительная проверка драматургического разнообразия (не только камера):
        signatures = {
            (v["row"].title.strip().lower(), v["row"].dramaturgy.strip().lower())
            for v in variants
        }
        if len(signatures) != VARIANT_COUNT:
            raise sb.StoryboardError("VARIANT_DRAMATURGY_NOT_DISTINCT", "Варианты должны отличаться драматургией и названием")

        # 2) Дешёвые control-кадры: начало/середина/конец каждого плана
        t_render = time.perf_counter()
        render_started_at: dict[str, float] = {}
        for item in variants:
            row = item["row"]
            doc = item["doc"]
            row.status = "control_rendering"
            result = bridge.enqueue_render(
                doc,
                profile="control",
                request_id=f"p65:{set_id}:v{row.variant_index}:control",
                audio=False,
            )
            row.control_job_id = str(result.get("job_id") or "")
            row.cinema_project_id = str(result.get("cinema_project_id") or "") or None
            row.cinema_revision = int(result["cinema_revision"]) if result.get("cinema_revision") is not None else None
            render_started_at[row.id] = time.perf_counter()
            db.commit()
        if any(not item["row"].control_job_id for item in variants):
            raise sb.StoryboardError("VARIANT_CONTROL_ENQUEUE_FAILED", "Cinema не вернул job_id для control-рендера")
        set_row.status = "control_rendering"
        db.commit()

        timeout_s = float(control_timeout_s or DEFAULT_CONTROL_TIMEOUT_S)
        deadline = time.perf_counter() + timeout_s
        pending = {item["row"].control_job_id: item for item in variants}
        states: dict[str, dict[str, Any]] = {}
        while pending and time.perf_counter() < deadline:
            for job_id in list(pending):
                live = bridge.job_status(job_id)
                state = str(live.get("state") or "").lower()
                if state in ("succeeded", "failed", "cancelled", "interrupted"):
                    states[job_id] = live
                    pending.pop(job_id)
            if pending:
                await asyncio.sleep(0.5)
        if pending:
            for item in variants:
                if item["row"].control_job_id in pending:
                    item["row"].status = "control_failed"
                    item["row"].error = f"control job timeout > {timeout_s:.0f}s"
            set_row.status = "failed"
            set_row.error = "control timeout"
            set_row.timings_json = _dumps({**timings, "control_render_s": round(time.perf_counter() - t_render, 3)})
            db.commit()
            raise sb.StoryboardError(
                "VARIANT_CONTROL_TIMEOUT",
                f"Control-кадры не завершились за {timeout_s:.0f} с",
                details={"pending_jobs": sorted(pending)},
            )
        for item in variants:
            row = item["row"]
            live = states.get(row.control_job_id or "") or {}
            if str(live.get("state") or "").lower() != "succeeded":
                row.status = "control_failed"
                row.error = _dumps(live.get("error") or live.get("state"))
                set_row.status = "failed"
                set_row.error = f"variant {row.variant_index} control failed"
                db.commit()
                raise sb.StoryboardError(
                    "VARIANT_CONTROL_FAILED",
                    f"Control-рендер варианта {row.variant_index} не завершился успешно",
                    details={"variant_index": row.variant_index, "job_id": row.control_job_id, "state": live.get("state")},
                )
            frames, contact = _publish_control_variant(
                db,
                task_id=task_id or "",
                project_id=project.id,
                set_id=set_id,
                variant_row=row,
                doc=item["doc"],
                job_id=row.control_job_id or "",
            )
            row.control_frames_json = _dumps(frames)
            row.contact_sheet_json = _dumps(contact)
            row.status = "control_ready"
            row.error = None
            timings[f"control_v{row.variant_index}_s"] = round(time.perf_counter() - render_started_at.get(row.id, t_render), 3)
        db.commit()
        timings["control_render_s"] = round(time.perf_counter() - t_render, 3)

        # 3) Критик: ТОЛЬКО бриф + реальные изображения контактных листов 3×3
        set_row.status = "judging"
        db.commit()
        critic_model = resolve_model_for_role("cinema_critic", "heavy")
        if not critic_model.get("supports_vision"):
            raise sb.StoryboardError(
                "CRITIC_VISION_REQUIRED",
                f"Модель критика {critic_model.get('name')} не поддерживает vision",
                details={"model": critic_model},
            )
        variant_images: list[dict[str, Any]] = []
        for item in variants:
            row = item["row"]
            contact = _loads(row.contact_sheet_json, {}) or {}
            artifact_id = contact.get("artifact_id")
            if not artifact_id:
                raise sb.StoryboardError("CRITIC_VISION_REQUIRED", f"У варианта {row.variant_index} нет contact sheet")
            variant_images.append({
                "variant_index": row.variant_index,
                "data": _read_artifact_bytes(db, artifact_id),
                "mime": "image/jpeg",
            })
        critic_messages, critic_payload_meta = build_critic_messages(
            critic_model,
            brief_text,
            _role_prompt("cinema_critic"),
            variant_images,
        )
        t_critic = time.perf_counter()
        critic_usage = await call_llm(critic_model, critic_messages)
        timings["critic_s"] = round(time.perf_counter() - t_critic, 3)
        critic_parsed = parse_critic_response(critic_usage.get("text") or "")
        selected_index = int(critic_parsed["selected_variant"])
        selected_row = next(v["row"] for v in variants if v["row"].variant_index == selected_index)
        critic_result = {
            "recommended_variant_id": selected_row.id,
            "recommended_index": selected_index,
            "weak_spot": critic_parsed["weak_spot"],
            "model": critic_usage.get("model") or critic_model.get("name"),
            "payload_meta": critic_payload_meta,
            "usage": {
                "duration_ms": critic_usage.get("duration_ms"),
                "tokens_in": critic_usage.get("tokens_in"),
                "tokens_out": critic_usage.get("tokens_out"),
                "cost_usd": critic_usage.get("cost_usd"),
            },
            "note": "критик получил только бриф и изображения контрольных кадров (без пояснений режиссёра)",
        }
        set_row.selected_variant_id = selected_row.id
        set_row.critic_result_json = _dumps(critic_result)
        cost["critic"] = {
            "model": critic_usage.get("model"),
            "duration_ms": critic_usage.get("duration_ms"),
            "tokens_in": critic_usage.get("tokens_in"),
            "tokens_out": critic_usage.get("tokens_out"),
            "cost_usd": critic_usage.get("cost_usd"),
        }
        total_s = round(time.perf_counter() - started, 3)
        timings["total_s"] = total_s
        timings["one_variant_average_s"] = round(total_s / VARIANT_COUNT, 3)
        total_tokens_in = sum(int((c or {}).get("tokens_in") or 0) for c in (cost.get("director"), cost.get("critic")))
        total_tokens_out = sum(int((c or {}).get("tokens_out") or 0) for c in (cost.get("director"), cost.get("critic")))
        known_costs = [float((c or {}).get("cost_usd")) for c in (cost.get("director"), cost.get("critic")) if (c or {}).get("cost_usd") is not None]
        total_cost = round(sum(known_costs), 6) if known_costs else None
        cost.update({
            "total_tokens_in": total_tokens_in,
            "total_tokens_out": total_tokens_out,
            "total_usd": total_cost,
            "one_variant_average_usd": round(total_cost / VARIANT_COUNT, 6) if total_cost is not None else None,
            "note": "DeepSeek — оценка по токенам; локальная vision-модель критика — 0 USD",
        })
        set_row.timings_json = _dumps(timings)
        set_row.cost_json = _dumps(cost)
        set_row.status = "ready"
        db.commit()

        # запись usage в общую таблицу (если задача есть)
        try:
            if task_id:
                sb.record_model_usage(
                    task_id=task_id,
                    role="cinema_creative_director",
                    model=str(director_usage.get("model") or director_model.get("name")),
                    mode="heavy",
                    call_kind="p65_variant_director",
                    duration_ms=int(timings.get("director_s", 0) * 1000),
                    tokens_in=director_usage.get("tokens_in"),
                    tokens_out=director_usage.get("tokens_out"),
                )
                sb.record_model_usage(
                    task_id=task_id,
                    role="cinema_critic",
                    model=str(critic_usage.get("model") or critic_model.get("name")),
                    mode="heavy",
                    call_kind="p65_critic",
                    duration_ms=int(timings.get("critic_s", 0) * 1000),
                    tokens_in=critic_usage.get("tokens_in"),
                    tokens_out=critic_usage.get("tokens_out"),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("P6.5: record_model_usage failed: %s", exc)

        return variant_set_to_dict(set_row, session=db, include_docs=True)
    except sb.StoryboardError:
        if set_row is not None:
            try:
                set_row.status = "failed"
                set_row.error = set_row.error or "variant cycle failed"
                db.commit()
            except Exception:  # noqa: BLE001
                pass
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("P6.5 variant cycle failed")
        if set_row is not None:
            try:
                set_row.status = "failed"
                set_row.error = f"{type(exc).__name__}: {exc}"
                db.commit()
            except Exception:  # noqa: BLE001
                pass
        raise sb.StoryboardError("P65_VARIANT_CYCLE_FAILED", f"{type(exc).__name__}: {exc}") from exc
    finally:
        if own_db:
            db.close()


# ── Чтение/выбор/API-представление ─────────────────────────────────

def variant_set_to_dict(
    row: CinemaStoryboardVariantSet,
    *,
    session: Any | None = None,
    include_docs: bool = False,
) -> dict[str, Any]:
    db = session or SessionLocal()
    own = session is None
    try:
        variants_rows = (
            db.query(CinemaStoryboardVariant)
            .filter(CinemaStoryboardVariant.set_id == row.id)
            .order_by(CinemaStoryboardVariant.variant_index)
            .all()
        )
        critic = _loads(row.critic_result_json, None)
        recommended_id = row.selected_variant_id
        selected_id = row.user_selected_variant_id or row.selected_variant_id
        variants = []
        for v in variants_rows:
            doc = _loads(v.storyboard_json, {}) if include_docs else None
            variants.append({
                "id": v.id,
                "variant_index": v.variant_index,
                "title": v.title,
                "dramaturgy": v.dramaturgy,
                "logline": v.logline,
                "visual_intent": v.visual_intent,
                "status": v.status,
                "storyboard_hash": v.storyboard_hash,
                "metrics": _loads(v.metrics_json, {}),
                "is_critic_recommended": v.id == recommended_id,
                "is_selected": v.id == selected_id,
                "is_user_selected": v.id == row.user_selected_variant_id,
                "control_job_id": v.control_job_id,
                "control_frames": _loads(v.control_frames_json, []),
                "contact_sheet": _loads(v.contact_sheet_json, None),
                "error": v.error,
                **({"storyboard": doc} if include_docs else {}),
            })
        timings = _loads(row.timings_json, {}) or {}
        cost = _loads(row.cost_json, {}) or {}
        return {
            "id": row.id,
            "project_id": row.project_id,
            "task_id": row.task_id,
            "conversation_id": row.conversation_id,
            "brief": row.brief,
            "status": row.status,
            "recommended_variant_id": recommended_id,
            "recommended_variant_index": (critic or {}).get("recommended_index"),
            "user_selected_variant_id": row.user_selected_variant_id,
            "selected_variant_id": selected_id,
            "critic": critic,
            "critic_recommended_index": (critic or {}).get("recommended_index"),
            "critic_weak_spot": (critic or {}).get("weak_spot"),
            "critic_payload_verified": bool((critic or {}).get("payload_meta", {}).get("verified")),
            "critic_payload_meta": (critic or {}).get("payload_meta"),
            "variants": variants,
            "timings": timings,
            "cost": cost,
            "comparison": {
                "three_variants": {
                    "time_s": timings.get("total_s"),
                    "cost_usd": cost.get("total_usd"),
                    "tokens_in": cost.get("total_tokens_in"),
                    "tokens_out": cost.get("total_tokens_out"),
                },
                "one_variant_average": {
                    "time_s": timings.get("one_variant_average_s"),
                    "cost_usd": cost.get("one_variant_average_usd"),
                    "note": "средняя доля одного варианта в этом прогоне (total / 3)",
                },
            },
            "error": row.error,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }
    finally:
        if own:
            db.close()


def get_variant_set(set_id: str, *, session: Any | None = None, include_docs: bool = False) -> dict[str, Any]:
    db = session or SessionLocal()
    own = session is None
    try:
        row = db.query(CinemaStoryboardVariantSet).filter(CinemaStoryboardVariantSet.id == set_id).first()
        if row is None:
            raise sb.StoryboardError("VARIANT_SET_NOT_FOUND", f"Набор вариантов {set_id} не найден")
        return variant_set_to_dict(row, session=db, include_docs=include_docs)
    finally:
        if own:
            db.close()


def latest_variant_set_dict(db, project_id: str) -> dict[str, Any] | None:
    try:
        row = (
            db.query(CinemaStoryboardVariantSet)
            .filter(CinemaStoryboardVariantSet.project_id == project_id)
            .order_by(CinemaStoryboardVariantSet.created_at.desc())
            .first()
        )
        if row is None:
            return None
        return variant_set_to_dict(row, session=db)
    except Exception:  # noqa: BLE001 — таблица может отсутствовать до миграции
        return None


def select_variant(
    set_id: str,
    variant_id: str,
    *,
    user_id: int | None = None,
    event_id: str | None = None,
    session: Any | None = None,
) -> dict[str, Any]:
    """Сохранить выбор пользователя (может отличаться от рекомендации критика)."""
    db = session or SessionLocal()
    own = session is None
    try:
        sb.ensure_tables()
        set_row = db.query(CinemaStoryboardVariantSet).filter(CinemaStoryboardVariantSet.id == set_id).first()
        if set_row is None:
            raise sb.StoryboardError("VARIANT_SET_NOT_FOUND", f"Набор вариантов {set_id} не найден")
        variant = (
            db.query(CinemaStoryboardVariant)
            .filter(CinemaStoryboardVariant.set_id == set_id, CinemaStoryboardVariant.id == variant_id)
            .first()
        )
        if variant is None:
            raise sb.StoryboardError("VARIANT_NOT_FOUND", f"Вариант {variant_id} не найден в наборе {set_id}")
        if set_row.status != "ready":
            raise sb.StoryboardError(
                "VARIANT_SET_NOT_READY",
                f"Набор вариантов ещё не готов (статус {set_row.status})",
                details={"status": set_row.status},
            )
        previous = set_row.user_selected_variant_id
        set_row.user_selected_variant_id = variant.id
        # запоминаем событие выбора в payload результата (идемпотентность по event_id)
        result = variant_set_to_dict(set_row, session=db)
        result["selection"] = {
            "variant_id": variant.id,
            "variant_index": variant.variant_index,
            "source": "user",
            "user_id": user_id,
            "event_id": event_id,
            "changed_from": previous,
            "differs_from_critic": bool(set_row.selected_variant_id and variant.id != set_row.selected_variant_id),
        }
        result["selected_storyboard"] = _loads(variant.storyboard_json, {})
        db.commit()
        return result
    finally:
        if own:
            db.close()
