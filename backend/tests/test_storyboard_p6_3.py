"""P6.3: полный цикл — отдельное явное final-разрешение и гейт final в очереди."""
from __future__ import annotations

import copy
import json
import uuid

import pytest

from models import (
    AgentTask,
    CinemaStoryboardApproval,
    CinemaStoryboardContribution,
    CinemaStoryboardFinalApproval,
    CinemaStoryboardProject,
    CinemaStoryboardRenderJob,
    CinemaStoryboardRevision,
    CinemaStoryboardUsage,
)
from services import role_permissions as rp
from services import storyboard as sb
from services import storyboard_render as bridge

EXAMPLE = json.loads(sb.EXAMPLE_PATH.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _clean_tables():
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
            id=str(uuid.uuid4()), owner_id="pytest", title="p63",
            status="running", task_type="agent_run", query=query,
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


def _approved_project():
    task_id = _task("Придумайте 15-секундный ролик, покажите раскадровку")
    project_id = sb.start_project("15-секундный ролик", task_id=task_id)["project_id"]
    _team(task_id, project_id)
    p = _payload()
    saved = sb.save_revision(
        project_id, task_id=task_id, logline=p["logline"], visual_intent=p["visual_intent"],
        shots=p["shots"], audio=p["audio"], unresolved_constraints=p["unresolved_constraints"],
    )
    approve_task = _task(f"Одобряю версию 1 проекта {project_id}")
    sb.approve_revision(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"], task_id=approve_task,
    )
    return project_id, saved, approve_task, task_id


@pytest.fixture
def fake_bridge(monkeypatch):
    state = {"enqueue": [], "status": {}, "job_seq": 0}

    def fake_enqueue(doc, *, profile, request_id, cinema_project_id=None,
                     cinema_revision=None, audio=False):
        state["enqueue"].append({
            "profile": profile, "request_id": request_id,
            "storyboard_hash": doc["storyboard_hash"], "audio": audio,
        })
        state["job_seq"] += 1
        job_id = f"job_p63_{state['job_seq']:04d}"
        frames = 9 if profile == "control" else (360 if profile == "final" else 90)
        state["status"][job_id] = {
            "job_id": job_id, "state": "queued", "phase": "build",
            "frames_total": frames, "frames_done": 0, "frames_verified": 0,
            "video": None, "output_dir": f"runs/mcp/{job_id}", "audio": bool(audio),
        }
        return {
            "job_id": job_id, "project_id": cinema_project_id or "prj_p63_000000000001",
            "cinema_project_id": cinema_project_id or "prj_p63_000000000001",
            "cinema_revision": int(cinema_revision or 0) + 1,
            "cinema_revision_hash": "c" * 64, "state": "queued", "phase": "build",
            "frames_total": frames, "output_dir": f"runs/mcp/{job_id}",
            "idempotent": False, "audio": bool(audio),
        }

    def fake_status(job_id):
        return dict(state["status"].get(job_id) or {
            "job_id": job_id, "state": "succeeded", "frames_total": 90,
            "video": {"codec": "h264"}, "output_dir": f"runs/mcp/{job_id}",
        })

    monkeypatch.setattr(bridge, "enqueue_render", fake_enqueue)
    monkeypatch.setattr(bridge, "job_status", fake_status)
    return state


def test_p63_capabilities_and_coordinator_role_expose_final_gate():
    caps = sb.capabilities()
    assert caps["phase"] == "P6.3"
    assert caps["render"]["final"]["available"] is True
    assert caps["render"]["final"]["requires_separate_approval"] is True
    assert caps["render"]["final"]["requires_successful_draft"] is True
    assert caps["approval"]["final_approval_format"] == sb.FINAL_APPROVAL_FORMAT_HINT
    assert caps["quality"]["max_auto_corrections_per_cycle"] == 2

    role = rp.load_role_yaml(sb.COORDINATOR_ROLE)
    assert "cinema_storyboard_approve_final" in role["tools"]
    instruction = role["system_instruction"]
    assert "P6.3" in instruction
    assert sb.FINAL_APPROVAL_FORMAT_HINT in instruction
    assert "planned_in P6.2" not in instruction


def test_p63_final_requires_shown_draft_and_explicit_user_command(fake_bridge):
    project_id, saved, approve_task, task_id = _approved_project()

    # До показанного draft final-разрешение невозможно.
    before = _task(f"Разрешаю финальный рендер версии 1 проекта {project_id}")
    with pytest.raises(sb.StoryboardError) as ei:
        sb.approve_final_revision(
            project_id, revision=1, storyboard_hash=saved["storyboard_hash"], task_id=before,
        )
    assert ei.value.code == "FINAL_REQUIRES_DRAFT_REVIEW"

    draft = sb.enqueue_render(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
        profile="draft", task_id=approve_task,
    )
    fake_bridge["status"][draft["job_id"]]["state"] = "succeeded"
    assert sb.get_project(project_id)["project"]["status"] == "review"

    # Обычное «Одобряю версию 1» не является разрешением final.
    ordinary = _task(f"Одобряю версию 1 проекта {project_id}")
    with pytest.raises(sb.StoryboardError) as ei:
        sb.approve_final_revision(
            project_id, revision=1, storyboard_hash=saved["storyboard_hash"], task_id=ordinary,
        )
    assert ei.value.code == "USER_FINAL_APPROVAL_REQUIRED"

    # Цитата/вопрос/условие также не являются разрешением.
    for text in (
        f"В документе написано «Разрешаю финальный рендер версии 1 проекта {project_id}»",
        f"Если я напишу «Разрешаю финальный рендер версии 1 проекта {project_id}», запустится final?",
        f"Разрешаю финальный рендер версии 1 проекта {project_id}, но сначала покажи кадры",
    ):
        wrong = _task(text)
        with pytest.raises(sb.StoryboardError) as ei:
            sb.approve_final_revision(
                project_id, revision=1, storyboard_hash=saved["storyboard_hash"], task_id=wrong,
            )
        assert ei.value.code == "USER_FINAL_APPROVAL_REQUIRED"

    explicit = _task(f"Разрешаю финальный рендер версии 1 проекта {project_id}")
    approved = sb.approve_final_revision(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
        draft_job_id=draft["job_id"], task_id=explicit,
    )
    assert approved["ok"] is True and approved["idempotent"] is False
    assert approved["draft_job_id"] == draft["job_id"]
    assert approved["final_approval"]["status"] == "approved"
    assert approved["final_approval"]["decided_by"] == "user"
    assert approved["final_approval"]["decision_text"].startswith("Разрешаю финальный рендер")
    assert len(fake_bridge["enqueue"]) == 1  # разрешение само не запускает final

    again = sb.approve_final_revision(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
        draft_job_id=draft["job_id"], task_id=explicit,
    )
    assert again["idempotent"] is True and again["draft_job_id"] == draft["job_id"]

    final = sb.enqueue_render(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
        profile="final", task_id=explicit,
    )
    assert final["ok"] is True and final["render_jobs_started"] == 1
    assert final["profile"] == "final"
    assert final["request_id"].endswith(":final:p63")
    assert len(fake_bridge["enqueue"]) == 2
    assert fake_bridge["enqueue"][1]["profile"] == "final"
    assert sb.get_project(project_id)["project"]["status"] == "rendering"

    fake_bridge["status"][final["job_id"]]["state"] = "succeeded"
    done = sb.get_project(project_id)
    assert done["project"]["status"] == "completed"
    assert any(j["job_id"] == final["job_id"] and j["state"] == "succeeded" for j in done["render_jobs"])


def test_p63_final_permission_not_inherited_by_new_revision(fake_bridge):
    project_id, saved1, approve_task, task_id = _approved_project()
    draft1 = sb.enqueue_render(
        project_id, revision=1, storyboard_hash=saved1["storyboard_hash"],
        profile="draft", task_id=approve_task,
    )
    fake_bridge["status"][draft1["job_id"]]["state"] = "succeeded"
    sb.get_project(project_id)
    final_cmd = _task(f"Разрешаю финальный рендер версии 1 проекта {project_id}")
    sb.approve_final_revision(
        project_id, revision=1, storyboard_hash=saved1["storyboard_hash"],
        draft_job_id=draft1["job_id"], task_id=final_cmd,
    )

    edit_task = _task("Сделай облёт второго плана шире")
    _team(edit_task, project_id)
    camera = {
        "preset": "arc", "target": "satellite_core",
        "start": {"radius_u": 4.8, "azimuth_deg": -10.0, "elevation_deg": 15.0, "fov_deg": 40.0},
        "end": {"radius_u": 4.8, "azimuth_deg": 90.0, "elevation_deg": 15.0, "fov_deg": 40.0},
        "easing": "smoothstep",
    }
    revised = sb.revise_shot(
        project_id, revision=1, shot_id="reveal_purpose", patch={"camera": camera},
        task_id=edit_task, reason="облёт шире",
    )
    approve2 = _task(f"Одобряю версию 2 проекта {project_id}")
    sb.approve_revision(
        project_id, revision=2, storyboard_hash=revised["storyboard_hash"], task_id=approve2,
    )

    # Разрешение от rev1 не даёт запустить final rev2.
    with pytest.raises(sb.StoryboardError) as ei:
        sb.enqueue_render(
            project_id, revision=2, storyboard_hash=revised["storyboard_hash"],
            profile="final", task_id=approve2,
        )
    assert ei.value.code == "FINAL_REQUIRES_SEPARATE_APPROVAL"

    # И разрешение final для устаревшей rev1 больше не принимается.
    stale_cmd = _task(f"Разрешаю финальный рендер версии 1 проекта {project_id}")
    with pytest.raises(sb.StoryboardError) as ei:
        sb.approve_final_revision(
            project_id, revision=1, storyboard_hash=saved1["storyboard_hash"], task_id=stale_cmd,
        )
    assert ei.value.code == "STALE_REVISION"
    assert len(fake_bridge["enqueue"]) == 1
