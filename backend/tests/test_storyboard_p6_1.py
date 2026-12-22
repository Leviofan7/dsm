"""P6.1: контракт раскадровки, версии, согласования, бюджет команды и публикация плана.

Запуск в контейнере backend:
    python -m pytest tests/test_storyboard_p6_1.py -q
"""
from __future__ import annotations

import asyncio
import copy
import json
import uuid

import pytest

from agent import llm_manager, mcp_manager
from agent.llm_manager import LLMManager, ModelEntry, ModelRegistry
from models import (
    AgentSubtask,
    AgentTask,
    Artifact,
    CinemaStoryboardApproval,
    CinemaStoryboardContribution,
    CinemaStoryboardFinalApproval,
    CinemaStoryboardProject,
    CinemaStoryboardRenderJob,
    CinemaStoryboardRevision,
    CinemaStoryboardUsage,
    ExecutionTrace,
)
from services import identity, role_permissions as rp, storyboard as sb

EXAMPLE = json.loads(sb.EXAMPLE_PATH.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _clean_storyboard_tables():
    sb.ensure_tables()
    db = sb.SessionLocal()
    try:
        for model in (
            CinemaStoryboardFinalApproval,
            CinemaStoryboardRenderJob,
            CinemaStoryboardUsage,
            CinemaStoryboardContribution,
            CinemaStoryboardApproval,
            CinemaStoryboardRevision,
            CinemaStoryboardProject,
        ):
            db.query(model).delete()
        db.commit()
    finally:
        db.close()
    yield


def _task(query: str) -> str:
    db = sb.SessionLocal()
    try:
        task = AgentTask(
            id=str(uuid.uuid4()),
            owner_id="pytest",
            title="storyboard test",
            status="running",
            task_type="agent_run",
            query=query,
        )
        db.add(task)
        db.commit()
        return task.id
    finally:
        db.close()


def _payload() -> dict:
    return {
        "logline": EXAMPLE["logline"],
        "visual_intent": EXAMPLE["visual_intent"],
        "shots": [
            {k: copy.deepcopy(s[k]) for k in (
                "shot_id", "purpose", "duration_ms", "shot_size", "camera", "lighting", "transition"
            )}
            for s in EXAMPLE["shots"]
        ],
        "audio": copy.deepcopy(EXAMPLE["audio"]),
        "unresolved_constraints": [],
    }


def _record_coordinator_usage(task_id: str) -> None:
    sb.record_model_usage(
        task_id=task_id,
        role=sb.COORDINATOR_ROLE,
        model="deepseek-chat",
        mode="light",
        call_kind="coordinator_round",
        duration_ms=100,
        tokens_in=50,
        tokens_out=20,
    )


def _team_contribute(project_id: str, task_id: str, roles=sb.SPECIALIST_ROLES) -> None:
    for role in roles:
        auth = sb.authorize_team_call(
            task_id=task_id,
            project_id=project_id,
            coordinator_role=sb.COORDINATOR_ROLE,
            target_role=role,
            prompt=f"Бриф для {role}",
        )
        sb.finish_team_call(
            auth["contribution_id"],
            status="completed",
            content_text=json.dumps({"role": role, "ok": True}),
            content_json={"role": role, "ok": True},
            model="deepseek-chat",
            mode="light",
            duration_ms=200,
            tokens_in=40,
            tokens_out=15,
        )


def _make_revision_1(task_query: str = "Придумайте 15-секундный ролик, покажите раскадровку"):
    task_id = _task(task_query)
    started = sb.start_project("15-секундный ролик про спутник", task_id=task_id)
    project_id = started["project_id"]
    _team_contribute(project_id, task_id)
    _record_coordinator_usage(task_id)
    p = _payload()
    saved = sb.save_revision(
        project_id,
        task_id=task_id,
        logline=p["logline"],
        visual_intent=p["visual_intent"],
        shots=p["shots"],
        audio=p["audio"],
        unresolved_constraints=p["unresolved_constraints"],
    )
    return task_id, project_id, saved


def _storyboard_state(project_id: str) -> dict:
    db = sb.SessionLocal()
    try:
        project = (
            db.query(CinemaStoryboardProject)
            .filter(CinemaStoryboardProject.id == project_id)
            .one()
        )
        approvals = (
            db.query(CinemaStoryboardApproval)
            .filter(CinemaStoryboardApproval.project_id == project_id)
            .order_by(CinemaStoryboardApproval.revision)
            .all()
        )
        return {
            "status": project.status,
            "current_revision": project.current_revision,
            "cancel_reason": project.cancel_reason,
            "approvals": [(a.revision, a.status, a.decided_by) for a in approvals],
        }
    finally:
        db.close()


class _McpContext:
    def __init__(self, role: str, task_id: str | None):
        meta = {"contextus/role": role}
        if task_id is not None:
            meta["contextus/task_id"] = task_id
        self.request_context = type("RC", (), {"meta": meta})()


# ── Схема, capabilities, пример ───────────────────────────────────

def test_example_validates_and_capabilities_honest():
    sb.validate_document(EXAMPLE)
    assert EXAMPLE["schema_version"] == sb.SCHEMA_VERSION
    assert EXAMPLE["duration_ms"] == 15000 and EXAMPLE["aspect_ratio"] == "16:9"
    assert len(EXAMPLE["shots"]) == 3
    assert sb.compute_storyboard_hash(EXAMPLE) == EXAMPLE["storyboard_hash"]

    caps = sb.capabilities()
    assert caps["schema_version"] == "cinema/storyboard/v1"
    assert caps["phase"] == "P6.3"
    assert caps["render"]["available"] is True
    assert caps["render"]["phase"] == "P6.3"
    assert caps["render"]["final"]["available"] is True
    assert caps["render"]["final"]["requires_separate_approval"] is True
    assert caps["render"]["final"]["requires_successful_draft"] is True
    orbit_sb = next(t for t in caps["templates"] if t["id"] == "orbit_storyboard")
    assert orbit_sb["available_for_storyboard"] is True
    assert orbit_sb["status"] == "available"
    assert set(caps["camera"]["presets"]) >= {"static", "dolly", "arc"}
    assert all(p["status"] == "available" for p in caps["camera"]["presets"].values())
    assert set(caps["tools"]["available"]) == set(sb.STORYBOARD_TOOLS)
    assert "cinema_storyboard_publish_preview" in caps["tools"]["available"]
    assert "cinema_storyboard_approve_final" in caps["tools"]["available"]
    assert caps["approval"]["final_approval_format"] == sb.FINAL_APPROVAL_FORMAT_HINT
    assert caps["quality"]["max_auto_corrections_per_cycle"] == 2
    assert caps["approval"]["requires_explicit_single_command"] is True
    assert caps["approval"]["requires_real_task_context"] is True
    assert caps["approval"]["approval_format"] == sb.APPROVAL_FORMAT_HINT
    assert caps["approval"]["cancel_format"] == sb.CANCEL_FORMAT_HINT
    assert any("final" in item for item in caps["limitations"])


def _expect_invalid(payload: dict, *codes: str):
    with pytest.raises(sb.StoryboardError) as ei:
        sb.validate_input_payload(**payload)
    err = ei.value
    all_codes = {err.code}
    if isinstance(err.details, dict):
        all_codes.update(e.get("code") for e in err.details.get("errors", []) if isinstance(e, dict))
    assert any(c in codes for c in all_codes), (err.code, err.details)
    assert err.details and "errors" in err.details
    return err


def test_schema_rejects_unknown_and_nonfinite_and_bad_presets():
    p = _payload()
    p["shots"][0]["unknown_field"] = 1
    _expect_invalid(p, "STORYBOARD_SCHEMA_INVALID")

    p = _payload()
    p["shots"][0]["camera"]["start"]["radius_u"] = "близко"
    _expect_invalid(p, "STORYBOARD_SCHEMA_INVALID")

    p = _payload()
    p["shots"][0]["camera"]["start"]["radius_u"] = float("nan")
    _expect_invalid(p, "NON_FINITE_NUMBER")

    p = _payload()
    p["shots"][0]["camera"]["preset"] = "zoom_3d"
    _expect_invalid(p, "STORYBOARD_SCHEMA_INVALID")

    p = _payload()
    p["audio"]["preset"] = "external_mp3"
    _expect_invalid(p, "STORYBOARD_SCHEMA_INVALID")

    p = _payload()
    p["shots"][0]["transition"] = "dissolve"
    _expect_invalid(p, "STORYBOARD_SCHEMA_INVALID")


def test_schema_rejects_sum_count_duplicates_and_camera_semantics():
    p = _payload()
    p["shots"][2]["duration_ms"] = 5000  # сумма 14000
    _expect_invalid(p, "DURATION_SUM_INVALID")

    p = _payload()
    p["shots"][1]["shot_id"] = p["shots"][0]["shot_id"]
    _expect_invalid(p, "DUPLICATE_SHOT_ID")

    p = _payload()
    p["shots"] = p["shots"][:2]
    _expect_invalid(p, "STORYBOARD_SCHEMA_INVALID", "SHOT_COUNT_INVALID")

    p = _payload()
    p["shots"][0]["camera"]["end"]["radius_u"] = 3.4  # static не должен двигаться
    _expect_invalid(p, "STATIC_CAMERA_MUST_NOT_MOVE")

    p = _payload()
    p["shots"][2]["camera"]["end"]["radius_u"] = 9.5  # dolly без радиального изменения
    _expect_invalid(p, "DOLLY_RADIUS_MUST_CHANGE")

    p = _payload()
    p["shots"][1]["camera"]["end"]["azimuth_deg"] = -5.0  # arc: |−5 − (−20)| = 15 < 20
    _expect_invalid(p, "ARC_AZIMUTH_OUT_OF_RANGE")

    p = _payload()
    p["shots"][0]["duration_ms"] = 4000.5
    _expect_invalid(p, "STORYBOARD_SCHEMA_INVALID")


def test_frame_mapping_is_exact_and_covers_fps():
    ranges6 = sb.frame_ranges(EXAMPLE, 6)
    ranges12 = sb.frame_ranges(EXAMPLE, 12)
    ranges24 = sb.frame_ranges(EXAMPLE, 24)
    for ranges, total in ((ranges6, 90), (ranges12, 180), (ranges24, 360)):
        assert sum(r["frame_count"] for r in ranges) == total
        assert ranges[0]["first_frame"] == 1
        assert ranges[-1]["last_frame"] == total
        for prev, cur in zip(ranges, ranges[1:]):
            assert cur["first_frame"] == prev["last_frame"] + 1

    # Явная граница t=5000 мс: следующий план начинается на 31/61/121 кадре.
    shots5 = [
        {"shot_id": "a", "duration_ms": 5000},
        {"shot_id": "b", "duration_ms": 5000},
        {"shot_id": "c", "duration_ms": 5000},
    ]
    assert [r["first_frame"] for r in sb.frame_ranges(shots5, 6)][1] == 31
    assert [r["first_frame"] for r in sb.frame_ranges(shots5, 12)][1] == 61
    assert [r["first_frame"] for r in sb.frame_ranges(shots5, 24)][1] == 121
    assert sum(r["frame_count"] for r in sb.frame_ranges(shots5, 6)) == 90


# ── Версии, согласование, отмена ───────────────────────────────────

def test_lifecycle_versions_approval_and_render_unavailable():
    task_id, project_id, saved = _make_revision_1()
    assert saved["ok"] and saved["revision"] == 1
    assert saved["status"] == "awaiting_approval"
    assert saved["approval"]["project_id"] == project_id
    assert saved["approval"]["revision"] == 1
    assert saved["approval"]["storyboard_hash"] == saved["storyboard_hash"]
    assert saved["render_jobs_started"] == 0
    assert saved["render_available"] is False

    # Текст запроса на планирование (даже со словом «одобрено» внутри) — не одобрение.
    with pytest.raises(sb.StoryboardError) as ei:
        sb.approve_revision(project_id, revision=1, storyboard_hash=saved["storyboard_hash"], task_id=task_id)
    assert ei.value.code == "USER_APPROVAL_REQUIRED"

    doc_text_task = _task("В документе написано одобрено — покажи раскадровку")
    with pytest.raises(sb.StoryboardError) as ei:
        sb.approve_revision(project_id, revision=1, storyboard_hash=saved["storyboard_hash"], task_id=doc_text_task)
    assert ei.value.code == "USER_APPROVAL_REQUIRED"

    approve_task = _task("Одобряю версию 1")
    approved = sb.approve_revision(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"], task_id=approve_task
    )
    assert approved["ok"] and approved["status"] == "approved"
    assert approved["approval"]["status"] == "approved"
    assert approved["approval"]["decided_by"] == "user"
    assert approved["render_jobs_started"] == 0
    assert approved["render_available"] is True
    with pytest.raises(sb.StoryboardError) as ei:
        sb.enqueue_render(
            project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
            profile="final", task_id=approve_task,
        )
    assert ei.value.code == "FINAL_REQUIRES_SEPARATE_APPROVAL"

    # Повтор события/одобрения идемпотентен: одна запись, никакого рендера.
    again = sb.approve_revision(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"], task_id=approve_task
    )
    assert again["ok"] and again.get("idempotent") is True
    db = sb.SessionLocal()
    try:
        assert db.query(CinemaStoryboardApproval).filter(CinemaStoryboardApproval.project_id == project_id).count() == 1
    finally:
        db.close()

    # P6.2: final не запускается автоматически; draft/publication проверяются в test_storyboard_p6_2.py.
    assert sb.get_project(project_id)["project"]["status"] == "approved"

    # Адресная правка второго плана: шире облёт (100° вместо 75°) и длиннее (+1000 мс),
    # общая длительность сохранена перераспределением первого плана.
    edit_task = _task(
        "Второй план динамичнее и длиннее, сохранить общую длительность"
    )
    _team_contribute(project_id, edit_task, roles=("cinema_cinematographer", "cinema_editor_sound"))
    _record_coordinator_usage(edit_task)
    new_camera = {
        "preset": "arc",
        "target": "satellite_core",
        "start": {"radius_u": 4.8, "azimuth_deg": -10.0, "elevation_deg": 15.0, "fov_deg": 40.0},
        "end": {"radius_u": 4.8, "azimuth_deg": 90.0, "elevation_deg": 15.0, "fov_deg": 40.0},
        "easing": "smoothstep",
    }
    revised = sb.revise_shot(
        project_id,
        revision=1,
        shot_id="reveal_purpose",
        patch={"duration_ms": 6000, "camera": new_camera},
        redistributions={"detail_intrigue": {"duration_ms": 3000}},
        task_id=edit_task,
        reason="второй план спокойнее и длиннее",
    )
    assert revised["ok"] and revised["revision"] == 2
    assert revised["status"] == "awaiting_approval"
    assert revised["old_revision_preserved"] is True
    assert revised["previous_approval_withdrawn"] is True
    affected = {a["shot_id"]: a for a in revised["affected_shots"]}
    assert set(affected) == {"detail_intrigue", "reveal_purpose"}
    assert affected["reveal_purpose"]["duration_ms_before"] == 5000
    assert affected["reveal_purpose"]["duration_ms_after"] == 6000
    assert affected["detail_intrigue"]["duration_ms_before"] == 4000
    assert affected["detail_intrigue"]["duration_ms_after"] == 3000
    assert "earth_scale" not in affected
    third_shot = next(s for s in revised["storyboard"]["shots"] if s["shot_id"] == "earth_scale")
    assert third_shot["duration_ms"] == 6000
    assert sum(s["duration_ms"] for s in revised["storyboard"]["shots"]) == 15000
    assert revised["storyboard"]["storyboard_hash"] != saved["storyboard_hash"]

    info = sb.get_project(project_id)
    assert [r["revision"] for r in info["revisions"]] == [1, 2]
    assert info["project"]["current_revision"] == 2
    assert info["project"]["status"] == "awaiting_approval"
    assert info["pending_approval"]["revision"] == 2
    # Старая версия и её историческое одобрение доступны.
    rev1 = sb.get_project(project_id, revision=1)
    assert rev1["storyboard"]["storyboard_hash"] == saved["storyboard_hash"]
    assert rev1["approval"]["revision"] == 1

    # Старая/устаревшая revision не может быть одобрена/исполнена.
    with pytest.raises(sb.StoryboardError) as ei:
        sb.approve_revision(
            project_id, revision=1, storyboard_hash=saved["storyboard_hash"], task_id=approve_task,
            user_text="Одобряю версию 1",
        )
    assert ei.value.code == "STALE_REVISION"
    stale_state = _storyboard_state(project_id)
    assert stale_state["status"] == "awaiting_approval"
    assert stale_state["approvals"] == [(1, "approved", "user"), (2, "pending", None)]
    with pytest.raises(sb.StoryboardError) as ei:
        sb.approve_revision(
            project_id, revision=2, storyboard_hash="0" * 64, task_id=approve_task,
            user_text="Одобряю версию 2",
        )
    assert ei.value.code == "APPROVAL_HASH_MISMATCH"
    assert _storyboard_state(project_id)["approvals"] == [(1, "approved", "user"), (2, "pending", None)]
    with pytest.raises(sb.StoryboardError) as ei:
        sb.approve_revision(
            project_id, revision=2, storyboard_hash=revised["storyboard_hash"], task_id=_task("Одобряю версию 1")
        )
    assert ei.value.code == "APPROVAL_REVISION_MISMATCH"
    assert _storyboard_state(project_id)["approvals"] == [(1, "approved", "user"), (2, "pending", None)]

    approve2 = _task("Одобряю версию 2")
    approved2 = sb.approve_revision(
        project_id, revision=2, storyboard_hash=revised["storyboard_hash"], task_id=approve2
    )
    assert approved2["ok"] and approved2["status"] == "approved"


def test_ambiguous_approval_and_explicit_resolution():
    t1, p1, s1 = _make_revision_1("Сделай ролик, покажи раскадровку")
    t2 = _task("Сделай второй ролик, покажи раскадровку")
    p2_start = sb.start_project("второй ролик", task_id=t2)
    p2 = p2_start["project_id"]
    _team_contribute(p2, t2)
    _record_coordinator_usage(t2)
    payload = _payload()
    s2 = sb.save_revision(
        p2, task_id=t2, logline=payload["logline"], visual_intent=payload["visual_intent"],
        shots=payload["shots"], audio=payload["audio"], unresolved_constraints=[],
    )
    generic_task = _task("Одобряю")
    with pytest.raises(sb.StoryboardError) as ei:
        sb.approve_revision(p1, revision=1, storyboard_hash=s1["storyboard_hash"], task_id=generic_task)
    assert ei.value.code == "APPROVAL_AMBIGUOUS"
    assert len(ei.value.details["candidates"]) == 2

    explicit_task = _task(f"Одобряю версию 1 проекта {p1}")
    res = sb.approve_revision(
        p1, revision=1, storyboard_hash=s1["storyboard_hash"], task_id=explicit_task
    )
    assert res["ok"] and res["status"] == "approved"
    assert sb.get_project(p2)["project"]["status"] == "awaiting_approval"


def test_cancel_blocks_late_specialist_and_versions():
    task_id = _task("Придумай ролик")
    started = sb.start_project("ролик", task_id=task_id)
    project_id = started["project_id"]
    auth = sb.authorize_team_call(
        task_id=task_id, project_id=project_id, coordinator_role=sb.COORDINATOR_ROLE,
        target_role="cinema_writer", prompt="бриф",
    )
    with pytest.raises(sb.StoryboardError) as ei:
        sb.cancel_project(project_id, reason="не надо", task_id=task_id)
    assert ei.value.code == "USER_CANCEL_REQUIRED"
    cancel_task = _task("Отмени проект")
    cancelled = sb.cancel_project(
        project_id, reason="пользователь отменил", task_id=cancel_task
    )
    assert cancelled["ok"] and cancelled["project"]["status"] == "cancelled"
    again = sb.cancel_project(
        project_id, reason="повтор", task_id=cancel_task
    )
    assert again["idempotent"] is True

    fin = sb.finish_team_call(
        auth["contribution_id"], status="completed", content_text='{"role":"cinema_writer"}',
        content_json={"role": "cinema_writer"}, model="deepseek-chat", duration_ms=10,
    )
    assert fin["project_cancelled"] is True
    assert fin["status"] == "cancelled"

    p = _payload()
    with pytest.raises(sb.StoryboardError) as ei:
        sb.save_revision(
            project_id, task_id=task_id, logline=p["logline"], visual_intent=p["visual_intent"],
            shots=p["shots"], audio=p["audio"], unresolved_constraints=[],
        )
    assert ei.value.code == "PROJECT_NOT_ACTIVE"
    with pytest.raises(sb.StoryboardError) as ei:
        sb.authorize_team_call(
            task_id=task_id, project_id=project_id, coordinator_role=sb.COORDINATOR_ROLE,
            target_role="cinema_art_director", prompt="поздно",
        )
    assert ei.value.code == "PROJECT_NOT_ACTIVE"


def test_revise_shot_rejects_missing_redistribution_and_stale():
    task_id, project_id, saved = _make_revision_1()
    edit_task = _task("Измени второй план")
    _team_contribute(project_id, edit_task, roles=("cinema_editor_sound",))
    with pytest.raises(sb.StoryboardError) as ei:
        sb.revise_shot(
            project_id, revision=1, shot_id="reveal_purpose", patch={"duration_ms": 6000},
            task_id=edit_task,
        )
    assert ei.value.code == "DURATION_SUM_INVALID"
    with pytest.raises(sb.StoryboardError) as ei:
        sb.revise_shot(
            project_id, revision=1, shot_id="reveal_purpose", patch={"unknown": 1},
            task_id=edit_task,
        )
    assert ei.value.code == "UNKNOWN_FIELD"
    with pytest.raises(sb.StoryboardError) as ei:
        sb.revise_shot(
            project_id, revision=1, shot_id="reveal_purpose", patch={"duration_ms": 6000},
            redistributions={"detail_intrigue": {"camera": {}}}, task_id=edit_task,
        )
    assert ei.value.code == "DISTRIBUTION_FIELD_NOT_ALLOWED"
    with pytest.raises(sb.StoryboardError) as ei:
        sb.revise_shot(
            project_id, revision=9, shot_id="reveal_purpose", patch={"purpose": "x"},
            task_id=edit_task,
        )
    assert ei.value.code == "STALE_REVISION"


# ── Бюджет команды, права, учёт ─────────────────────────────────────

def test_team_budget_and_rights():
    task_id = _task("Придумай ролик")
    project_id = sb.start_project("бриф", task_id=task_id)["project_id"]
    with pytest.raises(sb.StoryboardError) as ei:
        sb.authorize_team_call(
            task_id=task_id, project_id=project_id, coordinator_role="cinema_writer",
            target_role="cinema_art_director", prompt="нельзя",
        )
    assert ei.value.code == "DELEGATION_FORBIDDEN"
    with pytest.raises(sb.StoryboardError) as ei:
        sb.authorize_team_call(
            task_id=task_id, project_id=project_id, coordinator_role=sb.COORDINATOR_ROLE,
            target_role="coder", prompt="нельзя",
        )
    assert ei.value.code == "DELEGATION_TARGET_FORBIDDEN"

    def call(role: str):
        return sb.authorize_team_call(
            task_id=task_id, project_id=project_id, coordinator_role=sb.COORDINATOR_ROLE,
            target_role=role, prompt="бриф",
        )

    assert call("cinema_writer")["call_kind"] == "base"
    assert call("cinema_writer")["call_kind"] == "extra"
    assert call("cinema_writer")["call_kind"] == "extra"
    with pytest.raises(sb.StoryboardError) as ei:
        call("cinema_writer")
    assert ei.value.code == "TEAM_BUDGET_EXCEEDED"
    # Другие специалисты ещё имеют базовый вызов.
    assert call("cinema_cinematographer")["call_kind"] == "base"
    budget = sb.team_budget_status(task_id)
    assert budget["extra_used"] == 2 and budget["extra_limit"] == 2


def test_roles_permissions_doorman_and_config_wiring():
    assert rp.validate_role_permissions() == []
    for role in sb.CREATIVE_ROLES:
        assert role in llm_manager.ROLE_DEFAULTS
        assert llm_manager.ROLE_DEFAULTS[role] == "light"
        assert rp.load_role_yaml(role)
    coordinator = rp.load_role_yaml(sb.COORDINATOR_ROLE)
    assert set(sb.STORYBOARD_TOOLS) <= set(coordinator["tools"])
    assert "delegate_task" in coordinator["tools"]
    assert coordinator["delegate_to"] == list(sb.SPECIALIST_ROLES)
    for role in sb.SPECIALIST_ROLES:
        cfg = rp.load_role_yaml(role)
        assert "delegate_task" not in cfg["tools"]
        assert not cfg.get("delegate_to")
        assert "cinema_storyboard_publish_plan" not in cfg["tools"]
        assert "cinema_storyboard_enqueue_render" not in cfg["tools"]

    configs = json.loads(
        (sb.SCHEMA_PATH.parent.parent.parent / "config" / "agent_configs.json").read_text(encoding="utf-8")
    )
    for role in sb.CREATIVE_ROLES:
        assert "cinema-storyboard" in configs[role]["light"]["extra_mcps"]
        assert "cinema-storyboard" in configs[role]["heavy"]["extra_mcps"]

    roster_ids = {r["id"] for r in identity.agent_roster()}
    assert sb.COORDINATOR_ROLE in roster_ids
    assert "cinema_director" in roster_ids
    for role in sb.SPECIALIST_ROLES:
        assert role not in roster_ids  # вызываются только творческим режиссёром
    assert "Творческая команда Cinema" in identity.render_capabilities()

    doorman = rp.load_role_yaml("doorman")["system_instruction"]
    assert "cinema_creative_director" in doorman
    assert "cinema_director" in doorman and "job_" in doorman and "prj_" in doorman
    assert "НЕ `coder`" in doorman
    assert rp.load_role_yaml("cinema_director")["name"] == "Технический режиссёр Cinema"
    assert "cinema-mcp" in mcp_manager.known_server_names()
    assert "cinema-storyboard" in mcp_manager.known_server_names()


def test_storyboard_followup_router_uses_history_context():
    from agent.roles_impl.base_agent import storyboard_followup_requested

    history = [{
        "role": "assistant",
        "content": "Раскадровка sbp_2a08ae3fec2b · rev 1 · статус awaiting_approval",
    }]
    assert storyboard_followup_requested(
        "Второй план спокойнее и длиннее, сохранить общую длительность", history
    )
    assert storyboard_followup_requested("Одобряю версию 1", history)
    # Без контекста раскадровки обычная фраза не форсирует делегирование.
    assert not storyboard_followup_requested("Второй план спокойнее и длиннее", [])
    assert not storyboard_followup_requested("Обычный вопрос", history)


def test_delegate_tool_and_meta_wiring():
    tools = llm_manager.build_delegate_tool(
        "openai", allowed_ids=list(sb.SPECIALIST_ROLES), require_project=True, creative_team=True
    )
    fn = tools[0]["function"]
    assert fn["name"] == "delegate_task"
    assert set(fn["parameters"]["properties"]["target_agent"]["enum"]) == set(sb.SPECIALIST_ROLES)
    assert "project_id" in fn["parameters"]["properties"]
    assert "project_id" in fn["parameters"]["required"]

    doorman_tool = llm_manager.build_delegate_tool("openai")[0]["function"]
    assert "coder" in doorman_tool["description"]
    assert sb.COORDINATOR_ROLE in doorman_tool["parameters"]["properties"]["target_agent"]["enum"]
    for role in sb.SPECIALIST_ROLES:
        assert role not in doorman_tool["parameters"]["properties"]["target_agent"]["enum"]

    for tool in ("cinema_storyboard_capabilities", "cinema_storyboard_publish_plan", "cinema_storyboard_approve"):
        meta = llm_manager.LLMManager._role_meta(object(), tool, sb.COORDINATOR_ROLE, "task-1")
        assert meta["contextus/role"] == sb.COORDINATOR_ROLE
        assert meta["contextus/task_id"] == "task-1"
    assert llm_manager.LLMManager._role_meta(object(), "cinema_render", "cinema_director", "t") is None


# ── Публикация плана в артефакты ───────────────────────────────────

def test_publish_plan_artifacts_and_dedup():
    task_id, project_id, saved = _make_revision_1()
    pub = sb.publish_plan(project_id, revision=1, task_id=task_id)
    assert pub["ok"] and len(pub["artifacts"]) == 2
    kinds = {a["kind"] for a in pub["artifacts"]}
    assert kinds == {"plan", "file"}
    md = pub["plan_markdown"]
    assert "Таблица планов" in md
    assert saved["storyboard_hash"] in md
    assert "detail_intrigue" in md and "earth_scale" in md
    assert "Границы P6.3" in md and "final" in md.lower()
    assert "planned_in P6.2" not in md
    assert "cinema_writer" in md and "cinema_editor_sound" in md

    again = sb.publish_plan(project_id, revision=1, task_id=task_id)
    assert {a["artifact_id"] for a in again["artifacts"]} == {a["artifact_id"] for a in pub["artifacts"]}
    db = sb.SessionLocal()
    try:
        rows = db.query(Artifact).filter(Artifact.task_id == task_id).all()
        assert len(rows) == 2
        assert all(r.origin == "agent:cinema" for r in rows)
        plan_row = next(r for r in rows if r.kind == "plan")
        assert plan_row.mime == "text/markdown"
        meta = json.loads(plan_row.meta)
        assert meta["project_id"] == project_id and meta["revision"] == 1
        assert meta["storyboard_hash"] == saved["storyboard_hash"]
    finally:
        db.close()

    # Публикация без task_id и после отмены не создаёт артефакт.
    with pytest.raises(sb.StoryboardError) as ei:
        sb.publish_plan(project_id, revision=1, task_id=None)
    assert ei.value.code == "TASK_ID_REQUIRED"


def test_mcp_write_tool_is_only_for_coordinator():
    from mcp_servers import cinema_storyboard as cs

    class DummyCtx:
        def __init__(self, role: str, task_id: str):
            self.request_context = type("RC", (), {"meta": {
                "contextus/role": role, "contextus/task_id": task_id,
            }})()

    writer_ctx = DummyCtx("cinema_writer", _task("x"))
    out = json.loads(cs.cinema_storyboard_start(writer_ctx, "бриф"))
    assert out["ok"] is False and out["error"]["code"] == "ROLE_FORBIDDEN"
    caps = json.loads(cs.cinema_storyboard_capabilities())
    assert caps["render"]["available"] is True
    assert caps["render"]["final"]["available"] is True
    assert caps["render"]["final"]["requires_separate_approval"] is True


# ── Ограниченный вызов специалиста (fake LLM, без платного чата) ────

def _fake_llm(chat_impl):
    llm = LLMManager.__new__(LLMManager)
    registry = ModelRegistry()
    entry = ModelEntry(
        "deepseek-chat",
        {"provider": "deepseek", "model_id": "deepseek-chat"},
        {"type": "openai"},
    )
    entry.available = True
    entry.supports_tools = True
    registry.models = {"deepseek-chat": entry}
    registry.routing = {}
    llm.registry = registry

    class FakeMCP:
        is_started = False

        def get_tools_for_llm(self, *args, **kwargs):
            return []

    llm.mcp = FakeMCP()
    llm._chat = chat_impl
    return llm


def _openai_text(text: str):
    return {
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    }


def test_delegated_specialist_records_result_tokens_and_subtask():
    task_id = _task("Придумай ролик")
    project_id = sb.start_project("бриф", task_id=task_id)["project_id"]
    payload = json.dumps({"role": "cinema_writer", "logline": "Спутник и Земля", "shots": []})

    async def fake_chat(model, messages, tools=None):
        return _openai_text(payload)

    llm = _fake_llm(fake_chat)
    res = asyncio.run(llm._run_creative_specialist(
        task_id=task_id,
        coordinator_role=sb.COORDINATOR_ROLE,
        project_id=project_id,
        target_role="cinema_writer",
        structured_prompt="Бриф: 15 секунд, спутник",
        complexity="light",
        allowed_servers=["cinema-storyboard"],
    ))
    assert res["ok"] is True
    assert res["role"] == "cinema_writer"
    assert res["tokens_in"] == 11 and res["tokens_out"] == 7
    assert res["cost_usd"] is None
    assert res["result"]["logline"] == "Спутник и Земля"
    assert res["call_kind"] == "base"
    assert res["_events"] and res["_events"][0]["step"].startswith("subtask_started_")

    db = sb.SessionLocal()
    try:
        contrib = db.query(CinemaStoryboardContribution).filter(
            CinemaStoryboardContribution.id == res["contribution_id"]
        ).one()
        assert contrib.status == "completed" and contrib.role == "cinema_writer"
        assert contrib.tokens_in == 11 and contrib.tokens_out == 7
        assert contrib.content_json
        sub = db.query(AgentSubtask).filter(AgentSubtask.task_id == task_id).one()
        assert sub.status == "completed" and sub.target_role == "cinema_writer"
        trace = db.query(ExecutionTrace).filter(ExecutionTrace.task_id == task_id).one()
        assert trace.task_type_final == "cinema_writer" and trace.final_status == "success"
        usage = db.query(CinemaStoryboardUsage).filter(
            CinemaStoryboardUsage.task_id == task_id,
            CinemaStoryboardUsage.role == "cinema_writer",
        ).one()
        assert usage.tokens_in == 11 and usage.cost_usd is None
    finally:
        db.close()


def test_delegated_specialist_error_and_timeout_consume_budget(monkeypatch):
    task_id = _task("Придумай ролик")
    project_id = sb.start_project("бриф", task_id=task_id)["project_id"]

    async def no_response(model, messages, tools=None):
        return None

    llm = _fake_llm(no_response)
    failed = asyncio.run(llm._run_creative_specialist(
        task_id=task_id, coordinator_role=sb.COORDINATOR_ROLE, project_id=project_id,
        target_role="cinema_art_director", structured_prompt="бриф", complexity="light",
        allowed_servers=["cinema-storyboard"],
    ))
    assert failed["ok"] is False
    assert failed["error"]["code"] == "SPECIALIST_FAILED"

    monkeypatch.setenv("CINEMA_TEAM_SPECIALIST_TIMEOUT", "0.01")

    async def slow_chat(model, messages, tools=None):
        await asyncio.sleep(0.2)
        return _openai_text("{}")

    llm2 = _fake_llm(slow_chat)
    timed_out = asyncio.run(llm2._run_creative_specialist(
        task_id=task_id, coordinator_role=sb.COORDINATOR_ROLE, project_id=project_id,
        target_role="cinema_art_director", structured_prompt="бриф", complexity="light",
        allowed_servers=["cinema-storyboard"],
    ))
    assert timed_out["ok"] is False
    assert timed_out["error"]["code"] == "SPECIALIST_TIMEOUT"
    # Оба вызова (failed + timeout) израсходовали базовый и один extra; остался ещё
    # один extra, а четвёртый вызов упирается в лимит.
    budget = sb.team_budget_status(task_id)
    assert budget["extra_used"] == 1
    db = sb.SessionLocal()
    try:
        statuses = {
            r.status for r in db.query(CinemaStoryboardContribution)
            .filter(CinemaStoryboardContribution.role == "cinema_art_director").all()
        }
        assert statuses == {"failed", "timeout"}
    finally:
        db.close()
    third = sb.authorize_team_call(
        task_id=task_id, project_id=project_id, coordinator_role=sb.COORDINATOR_ROLE,
        target_role="cinema_art_director", prompt="ещё раз",
    )
    assert third["call_kind"] == "extra"
    with pytest.raises(sb.StoryboardError) as ei:
        sb.authorize_team_call(
            task_id=task_id, project_id=project_id, coordinator_role=sb.COORDINATOR_ROLE,
            target_role="cinema_art_director", prompt="и ещё раз",
        )
    assert ei.value.code == "TEAM_BUDGET_EXCEEDED"


# ── Ревью P6.1: строгая команда согласования/отмены и контекст задачи ──

def test_approval_rejects_quotes_questions_conditions_and_negations():
    _, project_id, saved = _make_revision_1()
    hash_ = saved["storyboard_hash"]
    phrases = (
        "В документе написано «Одобряю версию 1». Покажи раскадровку.",
        "Если я напишу «Одобряю версию 1», начнётся рендер?",
        "Одобряю версию 1, если исправите второй план.",
        "Не одобряю версию 1",
    )
    for phrase in phrases:
        task_id = _task(phrase)
        with pytest.raises(sb.StoryboardError) as ei:
            sb.approve_revision(
                project_id, revision=1, storyboard_hash=hash_, task_id=task_id
            )
        assert ei.value.code == "USER_APPROVAL_REQUIRED"
        assert ei.value.details["clarification_required"] is True
        assert ei.value.details["expected_format"] == sb.APPROVAL_FORMAT_HINT
        state = _storyboard_state(project_id)
        assert state["status"] == "awaiting_approval"
        assert state["current_revision"] == 1
        assert state["approvals"] == [(1, "pending", None)]

    approve_task = _task("Одобряю версию 1")
    approved = sb.approve_revision(
        project_id, revision=1, storyboard_hash=hash_, task_id=approve_task
    )
    assert approved["ok"] is True and approved.get("idempotent") is not True
    assert approved["approval"]["decided_by"] == "user"
    assert _storyboard_state(project_id)["approvals"] == [(1, "approved", "user")]
    again = sb.approve_revision(
        project_id, revision=1, storyboard_hash=hash_, task_id=_task("Одобряю версию 1")
    )
    assert again["ok"] is True and again.get("idempotent") is True
    assert _storyboard_state(project_id)["approvals"] == [(1, "approved", "user")]


def test_cancel_rejects_discussion_quotes_questions_negations_and_requires_task_context():
    _, project_id, _ = _make_revision_1()
    phrases = (
        "Что произойдёт, если я скажу «отмени проект»?",
        "Не отменяй проект, покажи раскадровку",
    )
    for phrase in phrases:
        with pytest.raises(sb.StoryboardError) as ei:
            sb.cancel_project(project_id, task_id=_task(phrase))
        assert ei.value.code == "USER_CANCEL_REQUIRED"
        assert ei.value.details["clarification_required"] is True
        assert ei.value.details["expected_format"] == sb.CANCEL_FORMAT_HINT
        state = _storyboard_state(project_id)
        assert state["status"] == "awaiting_approval"
        assert state["cancel_reason"] is None
        assert state["approvals"] == [(1, "pending", None)]

    with pytest.raises(sb.StoryboardError) as ei:
        sb.cancel_project(project_id, task_id=None)
    assert ei.value.code == "USER_CANCEL_REQUIRED"
    assert ei.value.details["reason"] == "task_context_missing"
    assert _storyboard_state(project_id)["status"] == "awaiting_approval"

    with pytest.raises(sb.StoryboardError) as ei:
        sb.cancel_project(project_id, task_id="missing-task")
    assert ei.value.code == "USER_CANCEL_REQUIRED"
    assert ei.value.details["reason"] == "task_not_found"
    assert _storyboard_state(project_id)["status"] == "awaiting_approval"

    valid_task = _task("Отмени проект")
    with pytest.raises(sb.StoryboardError) as ei:
        sb.cancel_project(project_id, task_id=valid_task, user_text="Отмени другой проект")
    assert ei.value.code == "TASK_CONTEXT_MISMATCH"
    assert _storyboard_state(project_id)["approvals"] == [(1, "pending", None)]

    cancelled = sb.cancel_project(project_id, reason="пользователь отменил", task_id=valid_task)
    assert cancelled["ok"] is True and cancelled.get("idempotent") is not True
    assert cancelled["project"]["status"] == "cancelled"
    state = _storyboard_state(project_id)
    assert state["approvals"] == [(1, "withdrawn", None)]
    assert state["cancel_reason"] == "пользователь отменил"
    again = sb.cancel_project(project_id, reason="повтор", task_id=valid_task)
    assert again["ok"] is True and again["idempotent"] is True
    assert _storyboard_state(project_id)["cancel_reason"] == "пользователь отменил"


def test_approval_requires_real_task_context_and_rejects_substitution():
    _, project_id, saved = _make_revision_1()
    hash_ = saved["storyboard_hash"]

    with pytest.raises(sb.StoryboardError) as ei:
        sb.approve_revision(
            project_id, revision=1, storyboard_hash=hash_, task_id=None,
            user_text="Одобряю версию 1",
        )
    assert ei.value.code == "USER_APPROVAL_REQUIRED"
    assert ei.value.details["reason"] == "task_context_missing"
    assert _storyboard_state(project_id)["approvals"] == [(1, "pending", None)]

    with pytest.raises(sb.StoryboardError) as ei:
        sb.approve_revision(
            project_id, revision=1, storyboard_hash=hash_, task_id="missing-task"
        )
    assert ei.value.code == "USER_APPROVAL_REQUIRED"
    assert ei.value.details["reason"] == "task_not_found"
    assert _storyboard_state(project_id)["approvals"] == [(1, "pending", None)]

    valid_task = _task("Одобряю версию 1")
    with pytest.raises(sb.StoryboardError) as ei:
        sb.approve_revision(
            project_id, revision=1, storyboard_hash=hash_, task_id=valid_task,
            user_text="Одобряю версию 2",
        )
    assert ei.value.code == "TASK_CONTEXT_MISMATCH"
    assert _storyboard_state(project_id)["approvals"] == [(1, "pending", None)]

    approved = sb.approve_revision(
        project_id, revision=1, storyboard_hash=hash_, task_id=valid_task
    )
    assert approved["ok"] is True and approved["status"] == "approved"
    assert _storyboard_state(project_id)["approvals"] == [(1, "approved", "user")]


def test_multiple_projects_cancel_ambiguity_and_mismatch_preserve_state():
    _, p1, s1 = _make_revision_1("Первый ролик")
    _, p2, _ = _make_revision_1("Второй ролик")

    with pytest.raises(sb.StoryboardError) as ei:
        sb.cancel_project(p1, task_id=_task("Отмени проект"))
    assert ei.value.code == "CANCEL_AMBIGUOUS"
    assert _storyboard_state(p1)["status"] == "awaiting_approval"
    assert _storyboard_state(p2)["status"] == "awaiting_approval"
    assert _storyboard_state(p1)["approvals"] == [(1, "pending", None)]
    assert _storyboard_state(p2)["approvals"] == [(1, "pending", None)]

    with pytest.raises(sb.StoryboardError) as ei:
        sb.cancel_project(p1, task_id=_task(f"Отмени проект {p2}"))
    assert ei.value.code == "CANCEL_PROJECT_MISMATCH"
    assert _storyboard_state(p1)["status"] == "awaiting_approval"
    assert _storyboard_state(p2)["status"] == "awaiting_approval"

    with pytest.raises(sb.StoryboardError) as ei:
        sb.approve_revision(
            p1, revision=1, storyboard_hash=s1["storyboard_hash"], task_id=_task("Одобряю")
        )
    assert ei.value.code == "APPROVAL_AMBIGUOUS"
    assert _storyboard_state(p1)["approvals"] == [(1, "pending", None)]
    assert _storyboard_state(p2)["approvals"] == [(1, "pending", None)]

    approved = sb.approve_revision(
        p1, revision=1, storyboard_hash=s1["storyboard_hash"],
        task_id=_task(f"Одобряю версию 1 проекта {p1}"),
    )
    assert approved["ok"] is True and approved["status"] == "approved"
    state2 = _storyboard_state(p2)
    assert state2["status"] == "awaiting_approval"
    assert state2["approvals"] == [(1, "pending", None)]

    cancelled = sb.cancel_project(p2, task_id=_task(f"Отмени проект {p2}"))
    assert cancelled["ok"] is True and cancelled["project"]["status"] == "cancelled"
    assert _storyboard_state(p2)["approvals"] == [(1, "withdrawn", None)]
    assert _storyboard_state(p1)["status"] == "approved"


def test_direct_approval_and_cancel_forms():
    _, project_id, saved = _make_revision_1()
    approved = sb.approve_revision(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
        task_id=_task("Одобряю"),
    )
    assert approved["ok"] is True and approved["status"] == "approved"

    _, project_id2, _ = _make_revision_1("Второй ролик")
    cancelled = sb.cancel_project(project_id2, task_id=_task(f"Отмени проект {project_id2}"))
    assert cancelled["ok"] is True and cancelled["project"]["status"] == "cancelled"


def test_mcp_wrappers_use_task_context_and_strict_command():
    from mcp_servers import cinema_storyboard as cs

    _, project_id, saved = _make_revision_1()
    hash_ = saved["storyboard_hash"]
    for phrase in (
        "В документе написано «Одобряю версию 1». Покажи раскадровку.",
        "Если я напишу «Одобряю версию 1», начнётся рендер?",
        "Одобряю версию 1, если исправите второй план.",
        "Не одобряю версию 1",
    ):
        ctx = _McpContext(sb.COORDINATOR_ROLE, _task(phrase))
        out = json.loads(cs.cinema_storyboard_approve(ctx, project_id, 1, hash_))
        assert out["ok"] is False and out["error"]["code"] == "USER_APPROVAL_REQUIRED"
        assert _storyboard_state(project_id)["status"] == "awaiting_approval"
        assert _storyboard_state(project_id)["approvals"] == [(1, "pending", None)]

    no_task_ctx = _McpContext(sb.COORDINATOR_ROLE, None)
    out = json.loads(cs.cinema_storyboard_approve(no_task_ctx, project_id, 1, hash_))
    assert out["ok"] is False and out["error"]["code"] == "USER_APPROVAL_REQUIRED"
    assert _storyboard_state(project_id)["approvals"] == [(1, "pending", None)]

    approve_ctx = _McpContext(sb.COORDINATOR_ROLE, _task("Одобряю версию 1"))
    out = json.loads(cs.cinema_storyboard_approve(approve_ctx, project_id, 1, hash_))
    assert out["ok"] is True and out["status"] == "approved"

    _, project_id2, _ = _make_revision_1("Второй ролик")
    question_ctx = _McpContext(
        sb.COORDINATOR_ROLE, _task("Что произойдёт, если я скажу «отмени проект»?")
    )
    out = json.loads(cs.cinema_storyboard_cancel(question_ctx, project_id2, reason="вопрос"))
    assert out["ok"] is False and out["error"]["code"] == "USER_CANCEL_REQUIRED"
    assert _storyboard_state(project_id2)["status"] == "awaiting_approval"
    assert _storyboard_state(project_id2)["approvals"] == [(1, "pending", None)]

    no_task_ctx2 = _McpContext(sb.COORDINATOR_ROLE, None)
    out = json.loads(cs.cinema_storyboard_cancel(no_task_ctx2, project_id2, reason="нет контекста"))
    assert out["ok"] is False and out["error"]["code"] == "USER_CANCEL_REQUIRED"
    assert _storyboard_state(project_id2)["approvals"] == [(1, "pending", None)]

    cancel_ctx = _McpContext(
        sb.COORDINATOR_ROLE, _task(f"Отмени проект {project_id2}")
    )
    out = json.loads(cs.cinema_storyboard_cancel(cancel_ctx, project_id2, reason="команда"))
    assert out["ok"] is True and out["project"]["status"] == "cancelled"
    assert _storyboard_state(project_id2)["approvals"] == [(1, "withdrawn", None)]
