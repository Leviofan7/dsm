"""P6.3-UX: «ОК»/кнопки привязаны к предложению, final отдельно, идемпотентность."""
from __future__ import annotations

import copy
import json
import uuid

import pytest

from models import (
    AgentTask,
    Artifact,
    CinemaStoryboardApproval,
    CinemaStoryboardContribution,
    CinemaStoryboardFinalApproval,
    CinemaStoryboardPreview,
    CinemaStoryboardProject,
    CinemaStoryboardProposal,
    CinemaStoryboardProposalEvent,
    CinemaStoryboardRenderJob,
    CinemaStoryboardRevision,
    CinemaStoryboardUsage,
    Conversation,
    Message,
    User,
)
from services import storyboard as sb
from services import storyboard_render as bridge
from services import storyboard_ux as ux

EXAMPLE = json.loads(sb.EXAMPLE_PATH.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _clean_ux_tables():
    sb.ensure_tables()
    ux.ensure_tables()
    db = sb.SessionLocal()
    try:
        for model in (
            CinemaStoryboardProposalEvent,
            CinemaStoryboardProposal,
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


def _task(conversation_id: str, query: str) -> str:
    db = sb.SessionLocal()
    try:
        task = AgentTask(
            id=str(uuid.uuid4()), conversation_id=conversation_id,
            owner_id="1", title="ux", status="completed", task_type="agent_run", query=query,
        )
        db.add(task)
        db.commit()
        return task.id
    finally:
        db.close()


def _conv() -> str:
    db = sb.SessionLocal()
    try:
        if not db.query(User).filter(User.id == 1).first():
            db.add(User(id=1, role="admin", display_name="Pytest admin"))
        conv = Conversation(id=str(uuid.uuid4()), title="P6.3-UX", user_id=1)
        db.add(conv)
        db.commit()
        return conv.id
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


def _team(task_id: str, project_id: str):
    for role in sb.SPECIALIST_ROLES:
        auth = sb.authorize_team_call(
            task_id=task_id, project_id=project_id, coordinator_role=sb.COORDINATOR_ROLE,
            target_role=role, prompt="бриф",
        )
        sb.finish_team_call(
            auth["contribution_id"], status="completed",
            content_text=json.dumps({"role": role}), content_json={"role": role},
            model="deepseek-chat", mode="light", duration_ms=10, tokens_in=10, tokens_out=5,
        )


def _awaiting_project(conv_id: str):
    task_id = _task(conv_id, "Придумайте ролик и покажите раскадровку")
    project_id = sb.start_project("15-секундный ролик", task_id=task_id)["project_id"]
    _team(task_id, project_id)
    p = _payload()
    saved = sb.save_revision(
        project_id, task_id=task_id, logline=p["logline"], visual_intent=p["visual_intent"],
        shots=p["shots"], audio=p["audio"], unresolved_constraints=p["unresolved_constraints"],
    )
    return project_id, saved, task_id


@pytest.fixture
def fake_bridge(monkeypatch):
    state = {"enqueue": [], "status": {}, "seq": 0}

    def fake_enqueue(doc, *, profile, request_id, cinema_project_id=None, cinema_revision=None, audio=False):
        state["enqueue"].append({"profile": profile, "request_id": request_id})
        state["seq"] += 1
        job_id = f"job_ux_{state['seq']:04d}"
        state["status"][job_id] = {
            "job_id": job_id, "state": "queued", "phase": "build",
            "frames_total": 90, "frames_done": 0, "frames_verified": 0,
            "progress": 0.0, "video": None, "output_dir": f"runs/mcp/{job_id}",
        }
        return {
            "job_id": job_id, "project_id": cinema_project_id or "prj_ux_000000000001",
            "cinema_project_id": cinema_project_id or "prj_ux_000000000001",
            "cinema_revision": int(cinema_revision or 0) + 1,
            "state": "queued", "phase": "build", "frames_total": 90,
            "output_dir": f"runs/mcp/{job_id}", "idempotent": False, "audio": bool(audio),
        }

    def fake_status(job_id):
        return dict(state["status"].get(job_id) or {
            "job_id": job_id, "state": "succeeded", "frames_total": 90, "frames_done": 90,
            "video": {"codec": "h264", "fps": 6.0}, "output_dir": f"runs/mcp/{job_id}",
        })

    monkeypatch.setattr(bridge, "enqueue_render", fake_enqueue)
    monkeypatch.setattr(bridge, "job_status", fake_status)
    return state


@pytest.mark.parametrize("text", ["ОК", "ок", "OK", "ok", "да", "Давай", "ок!", "OK."])
def test_p63_ux_short_consent_variants_are_recognized(text):
    assert ux._parse_short_consent(text)[0] is True


@pytest.mark.parametrize("text", ["ОК?", "В документе OK", "не надо", "ОК, если исправите свет", "ОК, но не сейчас"])
def test_p63_ux_non_consent_variants_are_rejected(text):
    assert ux._parse_short_consent(text)[0] is False


def test_p63_ux_agent_context_names_only_current_conversation_project():
    conv_a = _conv()
    conv_b = _conv()
    project_a, _, _ = _awaiting_project(conv_a)
    project_b, _, _ = _awaiting_project(conv_b)
    context_a = ux.conversation_agent_context(conv_a, 1)
    assert project_a in context_a
    assert project_b not in context_a
    assert "не проси пользователя его указать" in context_a
    context_b = ux.conversation_agent_context(conv_b, 1)
    assert project_b in context_b
    assert project_a not in context_b


def test_p63_ux_script_timing_and_frame_actions_are_derived_from_storyboard():
    conv_id = _conv()
    project_id, _, _ = _awaiting_project(conv_id)
    state = ux.conversation_state(conv_id, 1)
    revision = state["projects"][0]["revisions"][0]
    script = revision["script"]
    assert script["logline"] == EXAMPLE["logline"]
    assert script["visual_intent"] == EXAMPLE["visual_intent"]
    assert len(script["steps"]) == len(EXAMPLE["shots"])
    first, second, last = script["steps"]
    assert first["time_label"] == "00:00.0–00:04.0"
    assert first["title"] == "Интрига"
    assert "крупный план детали корпуса" in first["action"]
    assert "Камера неподвижна" in (first["motion_note"] or "")
    assert second["time_label"] == "00:04.0–00:09.0"
    assert second["motion_note"] is None  # arc 75° — движение заметное
    assert "небольшое" in (last["motion_note"] or "")  # dolly 9.5→11.5 ≈ 17%

    shots = revision["shots"]
    start = ux._frame_action(shots[0], 0.0, shots[1])
    middle = ux._frame_action(shots[1], 6.0, shots[2])
    end = ux._frame_action(shots[1], 8.9, shots[2])
    finale = ux._frame_action(shots[2], 14.9, None)
    assert start["phase"] == "start" and start["action"].startswith("Начало плана:")
    assert "Камера неподвижна" in start["action"]
    assert middle["phase"] == "middle" and "продолжает облёт" in middle["action"]
    assert end["phase"] == "end" and "склейка к плану 3" in end["action"]
    assert "Финальная точка ролика" in finale["action"]

    preview = {"ready": True, "frames": [{
        "frame": 1, "shot_id": "detail_intrigue", "time_s": 0.0, "time_label": "00:00.0",
    }]}
    enriched = ux._enrich_preview_frames(preview, shots)
    assert enriched["frames"][0]["phase"] == "start"
    assert enriched["frames"][0]["action"].startswith("Начало плана:")


def test_p63_ux_short_consent_binds_to_proposal_and_rejects_non_consent(fake_bridge, monkeypatch):
    conv_id = _conv()
    project_id, saved, _ = _awaiting_project(conv_id)
    state = ux.conversation_state(conv_id, 1)
    assert len(state["projects"]) == 1
    project = state["projects"][0]
    assert project["status"] == "awaiting_approval"
    active = project["active_proposal"]
    assert active and active["action"] == "draft"
    assert active["status"] == "active"
    assert len(fake_bridge["enqueue"]) == 0

    # Негативные/вопросительные/условные фразы — не согласие; состояние/очередь не меняются.
    for bad in ("ОК?", "В документе OK", "не надо", "ОК, если исправите свет"):
        decision = ux.resolve_chat_consent(conv_id, 1, bad, task_id=_task(conv_id, bad))
        assert decision["handled"] is False, bad
        assert decision["kind"] == "not_consent"
    assert len(fake_bridge["enqueue"]) == 0

    # «ОК» разрешает только показанное предложение draft и ставит ровно один draft.
    ok_task = _task(conv_id, "ОК")
    decision = ux.resolve_chat_consent(conv_id, 1, "ОК", task_id=ok_task)
    assert decision["handled"] is True and decision["kind"] == "accepted"
    assert decision["result"]["job_id"]
    assert len(fake_bridge["enqueue"]) == 1
    assert fake_bridge["enqueue"][0]["profile"] == "draft"

    db = sb.SessionLocal()
    try:
        project_row = db.query(CinemaStoryboardProject).filter_by(id=project_id).first()
        approval = db.query(CinemaStoryboardApproval).filter_by(project_id=project_id, revision=1).first()
        proposal = db.query(CinemaStoryboardProposal).filter_by(id=active["id"]).first()
        assert project_row.status == "rendering"
        assert approval.status == "approved" and approval.decided_by == "user"
        assert approval.decision_text == "ОК"
        assert proposal.status == "accepted"
        assert db.query(CinemaStoryboardFinalApproval).count() == 0
        event_id = proposal.decision_event_id
    finally:
        db.close()

    # Повтор того же события и повторный клик — без второго задания.
    again = ux.accept_proposal(
        active["id"], conversation_id=conv_id, user_id=1, event_id=event_id,
        source="chat", text="ОК", task_id=ok_task,
    )
    assert again["idempotent"] is True
    assert len(fake_bridge["enqueue"]) == 1

    # «ОК» после принятого draft не запускает final: активного final-предложения нет.
    second_ok = ux.resolve_chat_consent(conv_id, 1, "ОК", task_id=_task(conv_id, "ОК"))
    assert second_ok["handled"] is True and second_ok["kind"] == "no_proposal"
    assert len(fake_bridge["enqueue"]) == 1


def test_p63_ux_other_conversation_does_not_block_or_use_old_proposal(fake_bridge):
    conv_a = _conv()
    project_a, _, _ = _awaiting_project(conv_a)
    state_a = ux.conversation_state(conv_a, 1)
    active_a = state_a["projects"][0]["active_proposal"]
    assert active_a["project_id"] == project_a

    conv_b = _conv()
    state_b = ux.conversation_state(conv_b, 1)
    assert state_b["projects"] == []
    # В беседе без storyboard-истории «ОК» не трогает старый проект другой беседы.
    decision_b = ux.resolve_chat_consent(conv_b, 1, "ОК", task_id=_task(conv_b, "ОК"))
    assert decision_b["handled"] is False
    assert len(fake_bridge["enqueue"]) == 0

    # И в беседе A предложение всё ещё активно, без просьбы копировать ID.
    state_a2 = ux.conversation_state(conv_a, 1)
    assert state_a2["projects"][0]["active_proposal"]["id"] == active_a["id"]


def test_p63_ux_final_proposal_starts_only_from_shown_draft_and_is_separate(fake_bridge, monkeypatch):
    conv_id = _conv()
    project_id, saved, order_task = _awaiting_project(conv_id)
    state = ux.conversation_state(conv_id, 1)
    draft_proposal = state["projects"][0]["active_proposal"]

    # Кнопка «Сделать черновик» — реальное событие, не текст пользователя.
    accepted = ux.accept_proposal(
        draft_proposal["id"], conversation_id=conv_id, user_id=1,
        event_id="button:draft:1", source="button",
    )
    draft_job_id = accepted["job_id"]
    assert fake_bridge["enqueue"][-1]["profile"] == "draft"

    # Черновик завершён, но пока не показан: final-предложение не создаётся, final не запускается.
    fake_bridge["status"][draft_job_id].update({"state": "succeeded", "frames_done": 90, "progress": 1.0})
    preview = {
        "job_id": draft_job_id,
        "revision": 1,
        "ready": False,
        "video": {"artifact_id": "art_v", "title": "video", "url": "/api/artifacts/art_v/content", "mime": "video/mp4"},
        "contact_sheet": None,
        "frames": [{"artifact_id": "art_f", "title": "frame", "url": "/api/artifacts/art_f/content",
                    "frame": 1, "time_s": 0.0, "time_label": "00:00.0", "shot_id": "detail_intrigue"}],
        "qa": {
            "verdict": "needs_fix", "integrity_ok": True, "dark_frames": [1],
            "dark_shots": ["detail_intrigue"], "note": "Гейт качества: черновик не принят — тёмный кадр",
            "quality_gate": {
                "ok": False, "blocked": True, "available": True,
                "errors": [{"code": "QA_TOO_DARK", "message": "Порог яркости не пройден"}],
                "metrics": {"dark_frames": [1]},
            },
        },
        "quality_gate": {
            "ok": False, "blocked": True, "available": True,
            "errors": [{"code": "QA_TOO_DARK", "message": "Порог яркости не пройден"}],
            "metrics": {"dark_frames": [1]},
        },
    }
    monkeypatch.setattr(ux, "ensure_preview_view", lambda *a, **k: preview)
    state2 = ux.conversation_state(conv_id, 1)
    project2 = state2["projects"][0]
    assert project2["status"] == "review"
    # P6.4: тёмный черновик не отдаётся как готовый — final-предложение не создаётся.
    assert project2["active_proposal"] is None
    assert project2["quality_gate"]["blocked"] is True
    assert project2["current_preview"]["ready"] is False
    assert len(fake_bridge["enqueue"]) == 1

    # Чистый черновик (гейт пройден) — только теперь появляется отдельное предложение final.
    clean_preview = {
        **preview,
        "ready": True,
        "qa": {
            "verdict": "manual_review_required", "integrity_ok": True,
            "dark_frames": [], "dark_shots": [],
            "note": "Гейт качества: технических блокеров нет",
            "quality_gate": {
                "ok": True, "blocked": False, "available": True,
                "errors": [], "metrics": {"mean_luma_min": 42.0},
                "note": "Гейт качества: технических блокеров нет",
            },
        },
        "quality_gate": {
            "ok": True, "blocked": False, "available": True,
            "errors": [], "metrics": {"mean_luma_min": 42.0},
        },
    }
    monkeypatch.setattr(ux, "ensure_preview_view", lambda *a, **k: clean_preview)
    state3 = ux.conversation_state(conv_id, 1)
    project3 = state3["projects"][0]
    final_proposal = project3["active_proposal"]
    assert final_proposal and final_proposal["action"] == "final"
    assert final_proposal["estimate_text"]
    assert "блокеров нет" in (final_proposal["quality_note"] or "")
    assert len(fake_bridge["enqueue"]) == 1  # final сам не стартует

    # Отдельное событие кнопки final — и запуск ровно одного final.
    final_result = ux.accept_proposal(
        final_proposal["id"], conversation_id=conv_id, user_id=1,
        event_id="button:final:1", source="button",
    )
    assert final_result["action"] == "final"
    assert final_result["job_id"]
    assert fake_bridge["enqueue"][-1]["profile"] == "final"
    assert len(fake_bridge["enqueue"]) == 2

    db = sb.SessionLocal()
    try:
        fa = db.query(CinemaStoryboardFinalApproval).filter_by(project_id=project_id, revision=1).first()
        assert fa and fa.status == "approved" and fa.decided_by == "user"
        assert fa.decision_text and "Сделать финальное видео" in fa.decision_text
        assert fa.draft_job_id == draft_job_id
    finally:
        db.close()

    same = ux.accept_proposal(
        final_proposal["id"], conversation_id=conv_id, user_id=1,
        event_id="button:final:1", source="button",
    )
    assert same["idempotent"] is True
    assert len(fake_bridge["enqueue"]) == 2


def test_p63_ux_new_revision_supersedes_old_proposal_and_owner_is_checked(fake_bridge):
    conv_id = _conv()
    project_id, saved, task_id = _awaiting_project(conv_id)
    state = ux.conversation_state(conv_id, 1)
    old_prop = state["projects"][0]["active_proposal"]

    # Новая revision (без полного revise-цикла — проверяем инвалидацию предложения).
    db = sb.SessionLocal()
    try:
        old_rev = db.query(CinemaStoryboardRevision).filter_by(project_id=project_id, revision=1).first()
        doc = json.loads(old_rev.storyboard_json)
        doc["revision"] = 2
        doc["shots"][0]["duration_ms"] = 3500
        doc["shots"][1]["duration_ms"] = 5500
        doc["shots"][2]["duration_ms"] = 6000
        doc["storyboard_hash"] = sb.compute_storyboard_hash(doc)
        rev2 = CinemaStoryboardRevision(
            project_id=project_id, revision=2, brief_json=old_rev.brief_json,
            storyboard_json=json.dumps(doc, ensure_ascii=False),
            normalized_spec_json=old_rev.normalized_spec_json,
            storyboard_hash=doc["storyboard_hash"], provenance_json=old_rev.provenance_json,
            unresolved_json=old_rev.unresolved_json, created_by_role="cinema_creative_director",
            task_id=task_id,
        )
        db.add(rev2)
        db.add(CinemaStoryboardApproval(
            project_id=project_id, revision=2, storyboard_hash=doc["storyboard_hash"], status="pending",
        ))
        project = db.query(CinemaStoryboardProject).filter_by(id=project_id).first()
        project.current_revision = 2
        project.latest_hash = doc["storyboard_hash"]
        project.status = "awaiting_approval"
        db.commit()
    finally:
        db.close()

    state2 = ux.conversation_state(conv_id, 1)
    project2 = state2["projects"][0]
    new_prop = project2["active_proposal"]
    assert new_prop["revision"] == 2 and new_prop["action"] == "draft"
    assert new_prop["id"] != old_prop["id"]
    db = sb.SessionLocal()
    try:
        old_row = db.query(CinemaStoryboardProposal).filter_by(id=old_prop["id"]).first()
        assert old_row.status == "superseded"
    finally:
        db.close()

    with pytest.raises(sb.StoryboardError) as ei:
        ux.accept_proposal(old_prop["id"], conversation_id=conv_id, user_id=1,
                           event_id="button:old", source="button")
    assert ei.value.code == "PROPOSAL_NOT_ACTIVE"
    assert len(fake_bridge["enqueue"]) == 0
    with pytest.raises(sb.StoryboardError) as ei:
        ux.accept_proposal(new_prop["id"], conversation_id=conv_id, user_id=999,
                           event_id="button:foreign", source="button")
    assert ei.value.code == "PROPOSAL_FORBIDDEN"
    assert len(fake_bridge["enqueue"]) == 0
