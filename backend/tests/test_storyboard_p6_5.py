"""P6.5: три варианта, control-кадры start/mid/end, критик по изображениям и выбор."""

from __future__ import annotations

import copy
import io
import json
import uuid

import pytest
from PIL import Image

from models import (
    AgentTask,
    Artifact,
    CinemaStoryboardApproval,
    CinemaStoryboardContribution,
    CinemaStoryboardFinalApproval,
    CinemaStoryboardPreview,
    CinemaStoryboardProject,
    CinemaStoryboardQualityCheck,
    CinemaStoryboardRenderJob,
    CinemaStoryboardRevision,
    CinemaStoryboardUsage,
    CinemaStoryboardUserPolicy,
    CinemaStoryboardVariant,
    CinemaStoryboardVariantSet,
    Conversation,
    Message,
    User,
)
from services import artifacts as artifacts_service
from services import storyboard as sb
from services import storyboard_variants as sv


@pytest.fixture(autouse=True)
def _clean_p65_tables():
    sb.ensure_tables()
    db = sb.SessionLocal()
    try:
        for model in (
            CinemaStoryboardVariant,
            CinemaStoryboardVariantSet,
            CinemaStoryboardUserPolicy,
            CinemaStoryboardQualityCheck,
            CinemaStoryboardPreview,
            CinemaStoryboardFinalApproval,
            CinemaStoryboardRenderJob,
            CinemaStoryboardUsage,
            CinemaStoryboardContribution,
            CinemaStoryboardApproval,
            CinemaStoryboardRevision,
            CinemaStoryboardProject,
            Artifact,
            Message,
            AgentTask,
            Conversation,
            User,
        ):
            db.query(model).delete()
        db.commit()
    finally:
        db.close()
    yield


def _task(conversation_id: str | None = None) -> str:
    db = sb.SessionLocal()
    try:
        tid = str(uuid.uuid4())
        db.add(AgentTask(
            id=tid, owner_id="pytest", title="p65 test", status="running",
            task_type="agent_run", query="сделай 3 варианта раскадровки",
            conversation_id=conversation_id,
        ))
        db.commit()
        return tid
    finally:
        db.close()


def _project_with_task() -> tuple[str, str, str]:
    db = sb.SessionLocal()
    try:
        if not db.query(User).filter(User.id == 1).first():
            db.add(User(id=1, role="admin", display_name="Pytest admin"))
        cid = str(uuid.uuid4())
        db.add(Conversation(id=cid, title="P6.5", user_id=1))
        db.commit()
    finally:
        db.close()
    tid = _task(cid)
    started = sb.start_project("15-секундный ролик про спутник и Землю", task_id=tid)
    return started["project_id"], tid, cid


def _cam(kind: str, start: float, end: float = 0.0) -> dict:
    if kind == "dolly":
        pose = {"radius_u": start, "azimuth_deg": -20.0, "elevation_deg": 15.0, "fov_deg": 40.0}
        return {"preset": "dolly", "target": "satellite_core", "start": pose,
                "end": dict(pose, radius_u=end), "easing": "smoothstep"}
    if kind == "arc":
        pose = {"radius_u": start, "azimuth_deg": -30.0, "elevation_deg": 18.0, "fov_deg": 42.0}
        return {"preset": "arc", "target": "satellite_core", "start": pose,
                "end": dict(pose, azimuth_deg=end), "easing": "smoothstep"}
    pose = {"radius_u": start, "azimuth_deg": -10.0, "elevation_deg": 15.0, "fov_deg": 40.0}
    return {"preset": "static", "target": "earth_limb", "start": pose, "end": dict(pose), "easing": "smoothstep"}


def _audio() -> dict:
    return {"enabled": True, "preset": "orbit_ambient_v1", "seed": 22, "fade_in_ms": 300, "fade_out_ms": 500}


def _variant_payloads() -> list[dict]:
    def shot(sid: str, purpose: str, duration: int, size: str, camera: dict, key: float) -> dict:
        return {
            "shot_id": sid, "purpose": purpose, "duration_ms": duration,
            "shot_size": size, "camera": camera,
            "lighting": {"key_intensity": key, "key_direction_deg": 35.0},
            "transition": "cut",
        }

    return [
        {
            "variant_index": 1,
            "title": "Тайна детали",
            "dramaturgy": "Интрига через приближение к неизвестной детали и раскрытие её роли",
            "logline": "Деталь спутника оказывается ключом к системе.",
            "visual_intent": "Тесный старт, затем параллакс и масштаб.",
            "shots": [
                shot("v1_s1", "Приближение к загадочной детали", 5000, "close_up", _cam("dolly", 4.0, 3.0), 1.0),
                shot("v1_s2", "Дуга раскрывает связь с корпусом", 5000, "medium", _cam("arc", 5.0, 60.0), 1.1),
                shot("v1_s3", "Отдаление показывает Землю", 5000, "wide", _cam("dolly", 6.0, 8.0), 1.2),
            ],
            "audio": _audio(),
            "unresolved_constraints": [],
        },
        {
            "variant_index": 2,
            "title": "Обратный отсчёт масштаба",
            "dramaturgy": "Сначала масштаб Земли, затем спуск к спутнику и его назначению",
            "logline": "Мы видим планету, пока не понимаем, зачем она в кадре.",
            "visual_intent": "Обратный порядок раскрытия: от общего к частному.",
            "shots": [
                shot("v2_s1", "Облёт дальнего плана с Землёй", 4000, "extreme_wide", _cam("arc", 8.0, 40.0), 1.0),
                shot("v2_s2", "Отдаление от лимба к спутнику", 5500, "wide", _cam("dolly", 5.0, 7.0), 1.15),
                shot("v2_s3", "Обратная дуга к детали", 5500, "close_up", _cam("arc", 4.0, -80.0), 1.25),
            ],
            "audio": _audio(),
            "unresolved_constraints": [],
        },
        {
            "variant_index": 3,
            "title": "Диалог двух тел",
            "dramaturgy": "Ритм чередует спутник и Землю как двух собеседников",
            "logline": "Спутник и планета по очереди отвечают друг другу.",
            "visual_intent": "Контраст крупности и направления движения в каждом плане.",
            "shots": [
                shot("v3_s1", "Отдаление от детали к орбите", 4500, "medium", _cam("dolly", 4.0, 5.5), 0.95),
                shot("v3_s2", "Приближение к ядру спутника", 4500, "close_up", _cam("dolly", 6.0, 4.5), 1.05),
                shot("v3_s3", "Статичный финал с Землёй", 6000, "extreme_wide", _cam("static", 9.0), 1.2),
            ],
            "audio": _audio(),
            "unresolved_constraints": [],
        },
    ]


def _jpeg(color: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (160, 90), color)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80)
    return buf.getvalue()


def _save_test_image(db, task_id: str, filename: str, color: tuple[int, int, int], title: str, meta: dict) -> dict:
    row = artifacts_service.save_file(
        db, task_id=task_id, filename=filename, data=_jpeg(color),
        kind="image", title=title, mime="image/jpeg", origin="pytest", meta=meta,
    )
    return {
        "artifact_id": row.id,
        "title": row.title,
        "mime": row.mime,
        "size_bytes": row.size_bytes,
        "url": f"/api/artifacts/{row.id}/content",
    }


@pytest.fixture
def fake_variant_bridge(monkeypatch):
    state = {"enqueue": [], "published": []}

    def fake_enqueue(doc, *, profile, request_id, audio=False, **kwargs):
        state["enqueue"].append({"profile": profile, "request_id": request_id, "doc": doc})
        idx = len(state["enqueue"])
        return {
            "job_id": f"job_p65_{idx:04d}",
            "cinema_project_id": f"prj_p65_{idx}",
            "cinema_revision": 1,
            "state": "queued",
        }

    def fake_status(job_id):
        return {"job_id": job_id, "state": "succeeded", "frames_done": 9, "frames_total": 9}

    def fake_publish_variant(db, *, task_id, project_id, set_id, variant_row, doc, job_id):
        desired = sv._desired_frames(doc)
        frames = []
        for i, item in enumerate(desired):
            art = _save_test_image(
                db, task_id, f"{job_id}-frame-{item['frame']:04d}.jpg",
                ((i * 23) % 255, (i * 41) % 255, 120),
                f"Вариант {variant_row.variant_index}: кадр {item['frame']}",
                {"role": "control_frame", "frame": item["frame"], "shot_id": item["shot_id"],
                 "set_id": set_id, "variant_id": variant_row.id},
            )
            frames.append({**item, **art})
        contact = _save_test_image(
            db, task_id, f"p65-{set_id}-v{variant_row.variant_index}-contact-sheet.jpg",
            (30 + variant_row.variant_index * 20, 90, 150),
            f"P6.5 вариант {variant_row.variant_index}: contact sheet",
            {"role": "variant_contact_sheet", "set_id": set_id, "variant_id": variant_row.id},
        )
        state["published"].append({"variant": variant_row.variant_index, "frames": len(frames)})
        return frames, contact

    monkeypatch.setattr(sv.bridge, "enqueue_render", fake_enqueue)
    monkeypatch.setattr(sv.bridge, "job_status", fake_status)
    monkeypatch.setattr(sv, "_publish_control_variant", fake_publish_variant)
    return state


def test_p65_three_variants_control_frames_critic_images_and_user_select(monkeypatch, fake_variant_bridge):
    project_id, task_id, conv_id = _project_with_task()
    payloads = _variant_payloads()
    calls: list[tuple[dict, list]] = []

    async def fake_llm(model_cfg, messages):
        calls.append((model_cfg, messages))
        if not model_cfg.get("supports_vision"):
            return {
                "text": json.dumps({"variants": payloads}, ensure_ascii=False),
                "model": model_cfg["name"], "provider": "test",
                "duration_ms": 10, "tokens_in": 100, "tokens_out": 200, "cost_usd": 0.001,
            }
        # Критик обязан получить реальные изображения, а не текст.
        imgs = [m for m in messages if isinstance(m.get("images"), list)]
        assert imgs and len(imgs[0]["images"]) == 3
        assert all(len(x) > 100 for x in imgs[0]["images"])
        raw_user = str(imgs[0].get("content") or "")
        assert payloads[0]["logline"] not in raw_user
        assert payloads[0]["visual_intent"] not in raw_user
        return {
            "text": '{"selected_variant": 2, "weak_spot": "План 3 слишком поспешно меняет масштаб"}',
            "model": model_cfg["name"], "provider": "test",
            "duration_ms": 20, "tokens_in": 50, "tokens_out": 20, "cost_usd": 0.0,
        }

    result = __import__("asyncio").run(sv.create_variant_set(
        project_id,
        task_id=task_id,
        conversation_id=conv_id,
        variants_payload=None,
        llm_call=fake_llm,
        control_timeout_s=5,
    ))
    assert result["status"] == "ready"
    assert len(result["variants"]) == 3
    assert len(calls) == 2
    assert calls[0][0]["name"] == "deepseek-chat"
    assert calls[1][0]["name"] == "qwen2.5vl-vision"
    assert calls[0][0]["supports_vision"] is False
    assert calls[1][0]["supports_vision"] is True
    assert result["critic_payload_verified"] is True
    assert result["critic_payload_meta"]["image_count"] == 3
    assert result["critic_recommended_index"] == 2
    assert "масштаб" in result["critic_weak_spot"]
    for variant in result["variants"]:
        assert len(variant["control_frames"]) == 9
        phases = [(f["shot_index"], f["phase"]) for f in variant["control_frames"]]
        assert set(phases) == {
            (1, "start"), (1, "middle"), (1, "end"),
            (2, "start"), (2, "middle"), (2, "end"),
            (3, "start"), (3, "middle"), (3, "end"),
        }
        assert variant["contact_sheet"]["url"].startswith("/api/artifacts/")
        assert variant["status"] == "control_ready"
    assert fake_variant_bridge["published"] == [
        {"variant": 1, "frames": 9}, {"variant": 2, "frames": 9}, {"variant": 3, "frames": 9},
    ]
    assert result["timings"]["total_s"] >= 0
    assert result["cost"]["total_tokens_in"] == 150
    assert result["cost"]["total_tokens_out"] == 220

    # Пользователь может выбрать другой вариант, не тот, что рекомендовал критик.
    other_variant = next(v for v in result["variants"] if v["variant_index"] == 1)
    sel_db = sb.SessionLocal()
    try:
        selected = sv.select_variant(
            result["id"], other_variant["id"], user_id=1, event_id="variant:1", session=sel_db,
        )
    finally:
        sel_db.close()
    assert selected["user_selected_variant_id"] == other_variant["id"]
    assert selected["selection"]["differs_from_critic"] is True
    assert selected["selected_storyboard"]["storyboard_hash"] == other_variant["storyboard_hash"]

    # Состояние беседы отдаёт все три варианта в UI.
    from services import storyboard_ux as ux
    state = ux.conversation_state(conv_id, 1)
    project = next(p for p in state["projects"] if p["project_id"] == project_id)
    assert project["variant_set"]["id"] == result["id"]
    assert len(project["variant_set"]["variants"]) == 3


def test_p65_gate_failure_rejects_without_loops(monkeypatch, fake_variant_bridge):
    project_id, task_id, conv_id = _project_with_task()
    payloads = _variant_payloads()
    # Ломаем третий вариант: слабый dolly 10% (контрактный минимум 0.25 пройден, но гейт — нет).
    payloads[2]["shots"][0]["camera"] = _cam("dolly", 9.5, 8.55)
    calls = []

    async def fake_llm(model_cfg, messages):
        calls.append(model_cfg["name"])
        return {
            "text": json.dumps({"variants": payloads}, ensure_ascii=False),
            "model": model_cfg["name"], "provider": "test",
            "duration_ms": 5, "tokens_in": 10, "tokens_out": 10, "cost_usd": 0.0,
        }

    with pytest.raises(sb.StoryboardError) as ei:
        __import__("asyncio").run(sv.create_variant_set(
            project_id, task_id=task_id, conversation_id=conv_id,
            llm_call=fake_llm, control_timeout_s=5,
        ))
    assert ei.value.code == "VARIANT_GATE_FAILED"
    assert len(calls) == 1  # ровно одна итерация, без повторов
    assert not fake_variant_bridge["enqueue"]
    db = sb.SessionLocal()
    try:
        row = db.query(CinemaStoryboardVariantSet).filter_by(project_id=project_id).one()
        assert row.status == "failed"
    finally:
        db.close()


def test_p65_critic_requires_real_images_and_vision_model():
    model_text_only = {
        "name": "deepseek-chat", "model_id": "deepseek-chat",
        "provider_name": "deepseek", "provider_type": "openai",
        "base_url": "https://api.deepseek.com", "api_key": "x",
        "supports_vision": False, "supports_tools": True, "context_window": 65536,
    }
    with pytest.raises(sb.StoryboardError) as ei:
        sv.build_critic_messages(model_text_only, "бриф", "system", [
            {"variant_index": 1, "data": _jpeg((10, 20, 30))},
        ])
    assert ei.value.code == "CRITIC_VISION_REQUIRED"

    # Даже если сообщение собрано вручную без картинок — verify не пропустит.
    with pytest.raises(sb.StoryboardError) as ei2:
        sv.verify_critic_payload([
            {"role": "user", "content": "Вариант 1: просто текстовое описание кадров"},
        ])
    assert ei2.value.code == "CRITIC_VISION_PAYLOAD_MISSING"

    model_vision = {
        "name": "qwen2.5vl-vision", "model_id": "qwen2.5vl:7b",
        "provider_name": "ollama_vision", "provider_type": "ollama",
        "base_url": "http://host.docker.internal:11435", "api_key": "",
        "supports_vision": True, "supports_tools": False, "context_window": 32768,
    }
    messages, meta = sv.build_critic_messages(model_vision, "Бриф", "system", [
        {"variant_index": 1, "data": _jpeg((10, 20, 30))},
        {"variant_index": 2, "data": _jpeg((40, 50, 60))},
        {"variant_index": 3, "data": _jpeg((70, 80, 90))},
    ])
    assert meta["verified"] is True and meta["image_count"] == 3
    assert len(messages[1]["images"]) == 3
    assert all(len(x) > 50 for x in messages[1]["images"])


def test_p65_control_frames_can_opt_out_of_artifact_dedup():
    _project_id, task_id, _conv_id = _project_with_task()
    db = sb.SessionLocal()
    try:
        same = _jpeg((11, 22, 33))
        a = artifacts_service.save_file(
            db, task_id=task_id, filename="f64.jpg", data=same, kind="image", title="frame 64", meta={"frame": 64},
        )
        b = artifacts_service.save_file(
            db, task_id=task_id, filename="f77.jpg", data=same, kind="image", title="frame 77", meta={"frame": 77},
        )
        # обычный дедуп склеивает одинаковые байты; P6.5 обязан сохранить отдельные кадры
        assert a.id == b.id
        c = artifacts_service.save_file(
            db, task_id=task_id, filename="f90.jpg", data=same, kind="image", title="frame 90",
            meta={"frame": 90}, dedup=False,
        )
        assert c.id != a.id
        assert json.loads(c.meta)["frame"] == 90
    finally:
        db.close()


def test_p65_new_motion_request_replaces_saved_constraint():
    project_id, task1, conv_id = _project_with_task()
    shots = _variant_payloads()[0]["shots"]
    db = sb.SessionLocal()
    try:
        db.query(AgentTask).filter_by(id=task1).one().query = "План 1: сделай приближение"
        db.commit()
        p1 = sb._resolve_user_policy(db, project_id, task1, shots)
        assert [(c["shot_id"], c["required_motion"]) for c in p1["constraints"]] == [("v1_s1", "dolly_in")]

        # Новая просьба о движении — это замена сохранённого требования, а не второй конфликт.
        db2 = sb.SessionLocal()
        try:
            tid2 = _task(conv_id)
            task2 = db2.query(AgentTask).filter_by(id=tid2).one()
            task2.query = "План 1: сделай отдаление"
            db2.commit()
        finally:
            db2.close()
        db.expire_all()
        p2 = sb._resolve_user_policy(db, project_id, tid2, shots)
        assert [(c["shot_id"], c["required_motion"]) for c in p2["constraints"]] == [("v1_s1", "dolly_out")]
        assert [c["evidence"] for c in p2["constraints"]] == ["План 1: сделай отдаление"]

        stored = db.query(CinemaStoryboardUserPolicy).filter_by(project_id=project_id).one()
        assert stored.updated_by_task_id == tid2
        stored_constraints = json.loads(stored.constraints_json)
        assert len(stored_constraints) == 1
        assert stored_constraints[0]["required_motion"] == "dolly_out"
    finally:
        db.close()


def test_p65_desired_frames_are_exactly_start_middle_end_per_shot():
    raw = _variant_payloads()[0]
    payload = sb.validate_input_payload(
        logline=raw["logline"], visual_intent=raw["visual_intent"],
        shots=raw["shots"], audio=raw["audio"], unresolved_constraints=[],
    )
    doc = sb.build_document(
        project_id="sbp_p65test",
        revision=1,
        brief={"original_request": "Тестовый бриф P6.5", "normalized_brief": "Тестовый бриф P6.5"},
        provenance=[{
            "role": "cinema_creative_director", "model": "deepseek-chat", "task_id": "t",
            "duration_ms": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0,
            "contributions_count": 1,
        }],
        logline=payload["logline"], visual_intent=payload["visual_intent"],
        shots=payload["shots"], audio=payload["audio"],
        unresolved_constraints=payload["unresolved_constraints"],
    )
    items = sv._desired_frames(doc)
    assert len(items) == 9
    by_shot: dict[int, dict[str, int]] = {}
    for item in items:
        by_shot.setdefault(int(item["shot_index"]), {})[str(item["phase"])] = int(item["frame"])
    for idx, phases in by_shot.items():
        assert set(phases) == {"start", "middle", "end"}
        assert phases["start"] < phases["middle"] < phases["end"]
