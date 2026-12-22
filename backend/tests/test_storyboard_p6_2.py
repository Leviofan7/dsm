"""P6.2: storyboard → Cinema queue bridge, control/draft, идемпотентность, публикация <=9 кадров."""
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
            id=str(uuid.uuid4()), owner_id="pytest", title="p62",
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


def _approved_project(*, query_initial="Придумайте 15-секундный ролик, покажите раскадровку"):
    task_id = _task(query_initial)
    project_id = sb.start_project("15-секундный ролик", task_id=task_id)["project_id"]
    _team(task_id, project_id)
    p = _payload()
    saved = sb.save_revision(
        project_id, task_id=task_id, logline=p["logline"], visual_intent=p["visual_intent"],
        shots=p["shots"], audio=p["audio"], unresolved_constraints=p["unresolved_constraints"],
    )
    approve_task = _task("Одобряю версию 1")
    approved = sb.approve_revision(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"], task_id=approve_task,
    )
    return project_id, saved, approve_task, task_id


@pytest.fixture
def fake_bridge(monkeypatch):
    state = {"enqueue": [], "publish": [], "cancel": [], "status": {}, "job_seq": 0}

    def fake_enqueue(doc, *, profile, request_id, cinema_project_id=None,
                     cinema_revision=None, audio=False):
        state["enqueue"].append({
            "storyboard_hash": doc["storyboard_hash"], "profile": profile,
            "request_id": request_id, "cinema_project_id": cinema_project_id,
            "cinema_revision": cinema_revision, "audio": audio,
        })
        state["job_seq"] += 1
        job_id = f"job_p62_{state['job_seq']:04d}"
        cinema_project = cinema_project_id or "prj_p62_000000000001"
        cinema_rev = int(cinema_revision or 0) + 1
        state["status"][job_id] = {
            "job_id": job_id, "state": "queued", "phase": "build",
            "frames_total": 9 if profile == "control" else 90,
            "frames_done": 0, "frames_verified": 0,
            "video": None, "output_dir": f"runs/mcp/{job_id}", "audio": bool(audio),
        }
        return {
            "job_id": job_id, "project_id": cinema_project, "cinema_project_id": cinema_project,
            "cinema_revision": cinema_rev, "cinema_revision_hash": "c" * 64,
            "state": "queued", "phase": "build", "frames_total": 9 if profile == "control" else 90,
            "output_dir": f"runs/mcp/{job_id}", "idempotent": False, "audio": bool(audio),
            "storyboard_hash": doc["storyboard_hash"],
        }

    def fake_status(job_id):
        return dict(state["status"].get(job_id) or {
            "job_id": job_id, "state": "succeeded", "frames_total": 90,
            "video": {"codec": "h264"}, "output_dir": f"runs/mcp/{job_id}",
        })

    def fake_publish(job_id, *, task_id, project_id, revision, storyboard_hash,
                     frames=None, include_video=False, title=""):
        state["publish"].append({
            "job_id": job_id, "task_id": task_id, "project_id": project_id,
            "revision": revision, "storyboard_hash": storyboard_hash,
            "frames": frames, "include_video": include_video,
        })
        return {
            "ok": True, "job_id": job_id, "project_id": project_id, "revision": revision,
            "storyboard_hash": storyboard_hash, "job_profile": "draft",
            "frames": frames or [1, 12, 24, 25, 39, 54, 55, 72, 90],
            "max_control_frames": 9,
            "artifacts": [{"artifact_id": f"art_{len(state['publish'])}", "kind": "image"}],
            "skipped": [],
        }

    def fake_cancel(job_id):
        state["cancel"].append(job_id)
        if job_id in state["status"]:
            state["status"][job_id]["state"] = "cancelled"
        return {"job_id": job_id, "state": "cancelled", "action": "cancel_requested"}

    monkeypatch.setattr(bridge, "enqueue_render", fake_enqueue)
    monkeypatch.setattr(bridge, "job_status", fake_status)
    monkeypatch.setattr(bridge, "publish_preview", fake_publish)
    monkeypatch.setattr(bridge, "cancel_job", fake_cancel)
    return state


def test_p62_enqueue_control_draft_idempotency_and_final_rejected(fake_bridge):
    project_id, saved, approve_task, task_id = _approved_project()

    draft = sb.enqueue_render(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
        profile="draft", task_id=approve_task,
    )
    assert draft["ok"] is True and draft["render_jobs_started"] == 1
    assert draft["job_id"].startswith("job_p62_")
    assert draft["cinema_project_id"] == "prj_p62_000000000001"
    assert draft["profile"] == "draft"
    assert draft["request_id"].endswith(":draft:p62")
    assert fake_bridge["enqueue"][0]["audio"] is bool(EXAMPLE["audio"]["enabled"])
    assert sb.get_project(project_id)["project"]["status"] == "rendering"

    again = sb.enqueue_render(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
        profile="draft", task_id=approve_task,
    )
    assert again["ok"] is True and again["idempotent"] is True
    assert again["job_id"] == draft["job_id"] and again["render_jobs_started"] == 0
    assert len(fake_bridge["enqueue"]) == 1

    control = sb.enqueue_render(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
        profile="control", task_id=approve_task,
    )
    assert control["ok"] is True and control["job_id"] != draft["job_id"]
    assert control["frames_total"] == 9
    second_call = fake_bridge["enqueue"][1]
    assert second_call["profile"] == "control"
    assert second_call["cinema_project_id"] == draft["cinema_project_id"]
    assert second_call["cinema_revision"] == 1
    assert second_call["audio"] is False

    info = sb.get_project(project_id)
    assert len(info["render_jobs"]) == 2
    assert {j["profile"] for j in info["render_jobs"]} == {"draft", "control"}

    with pytest.raises(sb.StoryboardError) as ei:
        sb.enqueue_render(
            project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
            profile="final", task_id=approve_task,
        )
    assert ei.value.code == "FINAL_REQUIRES_SEPARATE_APPROVAL"
    assert len(fake_bridge["enqueue"]) == 2

    with pytest.raises(sb.StoryboardError) as ei:
        sb.enqueue_render(
            project_id, revision=1, storyboard_hash="0" * 64,
            profile="draft", task_id=approve_task,
        )
    assert ei.value.code == "STORYBOARD_HASH_MISMATCH"


def test_p62_second_storyboard_revision_creates_new_cinema_revision(fake_bridge):
    project_id, saved1, approve_task, task_id = _approved_project()
    first = sb.enqueue_render(
        project_id, revision=1, storyboard_hash=saved1["storyboard_hash"],
        profile="draft", task_id=approve_task,
    )
    edit_task = _task("Второй план динамичнее и длиннее")
    _team(edit_task, project_id)
    new_camera = {
        "preset": "arc", "target": "satellite_core",
        "start": {"radius_u": 4.8, "azimuth_deg": -10.0, "elevation_deg": 15.0, "fov_deg": 40.0},
        "end": {"radius_u": 4.8, "azimuth_deg": 90.0, "elevation_deg": 15.0, "fov_deg": 40.0},
        "easing": "smoothstep",
    }
    revised = sb.revise_shot(
        project_id, revision=1, shot_id="reveal_purpose",
        patch={"duration_ms": 6000, "camera": new_camera},
        redistributions={"detail_intrigue": {"duration_ms": 3000}},
        task_id=edit_task, reason="второй план динамичнее и длиннее",
    )
    assert revised["revision"] == 2
    approve2 = _task("Одобряю версию 2")
    sb.approve_revision(
        project_id, revision=2, storyboard_hash=revised["storyboard_hash"], task_id=approve2,
    )
    second = sb.enqueue_render(
        project_id, revision=2, storyboard_hash=revised["storyboard_hash"],
        profile="draft", task_id=approve2,
    )
    assert second["job_id"] != first["job_id"]
    call = fake_bridge["enqueue"][1]
    assert call["cinema_project_id"] == first["cinema_project_id"]
    assert call["cinema_revision"] == 1  # bridge creates Cinema revision 2 from base revision 1
    assert second["cinema_revision"] == 2
    assert second["storyboard_hash"] == revised["storyboard_hash"]
    rows = sb.SessionLocal()
    try:
        all_rows = rows.query(CinemaStoryboardRenderJob).order_by(CinemaStoryboardRenderJob.created_at).all()
        assert {r.revision for r in all_rows} == {1, 2}
    finally:
        rows.close()


def test_p62_publish_preview_limits_and_mcp_wrapper(fake_bridge):
    project_id, saved, approve_task, task_id = _approved_project()
    enq = sb.enqueue_render(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
        profile="control", task_id=approve_task,
    )
    job_id = enq["job_id"]
    out = sb.publish_preview(
        project_id, revision=1, job_id=job_id, frames=[1, 12, 24, 25, 39, 54, 55, 72, 90],
        include_video=False, task_id=task_id,
    )
    assert out["ok"] is True and out["frames"] == [1, 12, 24, 25, 39, 54, 55, 72, 90]
    assert len(out["frames"]) <= 9
    call = fake_bridge["publish"][0]
    assert call["job_id"] == job_id and call["task_id"] == task_id

    with pytest.raises(sb.StoryboardError) as ei:
        sb.publish_preview(
            project_id, revision=1, job_id=job_id,
            frames=list(range(1, 11)), task_id=task_id,
        )
    assert ei.value.code == "TOO_MANY_CONTROL_FRAMES"

    with pytest.raises(sb.StoryboardError) as ei:
        sb.publish_preview(project_id, revision=1, job_id="job_other", task_id=task_id)
    assert ei.value.code == "RENDER_JOB_NOT_FOUND"

    from mcp_servers import cinema_storyboard as cs

    class Ctx:
        def __init__(self, role, tid):
            self.request_context = type("RC", (), {"meta": {
                "contextus/role": role, "contextus/task_id": tid,
            }})()

    ctx = Ctx(sb.COORDINATOR_ROLE, task_id)
    mcp_out = json.loads(cs.cinema_storyboard_publish_preview(
        ctx, project_id, 1, job_id=job_id, frames="1,12,24,25,39,54,55,72,90",
        include_video=False,
    ))
    assert mcp_out["ok"] is True
    assert len(mcp_out["frames"]) <= 9
    writer_out = json.loads(cs.cinema_storyboard_publish_preview(
        Ctx("cinema_writer", task_id), project_id, 1, job_id=job_id,
    ))
    assert writer_out["ok"] is False and writer_out["error"]["code"] == "ROLE_FORBIDDEN"


def test_p62_camera_only_revision_changes_only_target_shot(fake_bridge):
    project_id, saved, approve_task, task_id = _approved_project()
    old_doc = json.loads(
        sb.SessionLocal().query(CinemaStoryboardRevision).filter(
            CinemaStoryboardRevision.project_id == project_id,
            CinemaStoryboardRevision.revision == 1,
        ).one().storyboard_json
    )
    edit_task = _task("Сделай облёт камеры второго плана шире")
    _team(edit_task, project_id)
    new_camera = {
        "preset": "arc", "target": "satellite_core",
        "start": {"radius_u": 4.8, "azimuth_deg": -10.0, "elevation_deg": 15.0, "fov_deg": 40.0},
        "end": {"radius_u": 4.8, "azimuth_deg": 90.0, "elevation_deg": 15.0, "fov_deg": 40.0},
        "easing": "smoothstep",
    }
    revised = sb.revise_shot(
        project_id, revision=1, shot_id="reveal_purpose",
        patch={"camera": new_camera}, task_id=edit_task, reason="облёт шире",
    )
    assert revised["revision"] == 2
    assert revised["storyboard_hash"] != saved["storyboard_hash"]
    assert revised["affected_shots"] == [{
        "shot_id": "reveal_purpose", "changed_fields": ["camera"],
        "duration_ms_before": old_doc["shots"][1]["duration_ms"],
        "duration_ms_after": old_doc["shots"][1]["duration_ms"],
    }]
    new_doc = revised["storyboard"]
    for idx in (0, 2):
        assert new_doc["shots"][idx]["camera"] == old_doc["shots"][idx]["camera"]
        assert new_doc["shots"][idx]["duration_ms"] == old_doc["shots"][idx]["duration_ms"]
    assert new_doc["shots"][1]["camera"]["preset"] == "arc"
    assert new_doc["shots"][1]["camera"]["end"]["azimuth_deg"] == 90.0
    old_rev = sb.get_project(project_id, revision=1)
    assert old_rev["storyboard"]["storyboard_hash"] == saved["storyboard_hash"]


def test_p62_cancel_project_cancels_active_render_job(fake_bridge):
    project_id, saved, approve_task, task_id = _approved_project()
    enq = sb.enqueue_render(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
        profile="draft", task_id=approve_task,
    )
    cancel_task = _task("Отмени проект")
    cancelled = sb.cancel_project(project_id, reason="пользователь отменил", task_id=cancel_task)
    assert cancelled["ok"] is True and cancelled["project"]["status"] == "cancelled"
    assert fake_bridge["cancel"] == [enq["job_id"]]
    assert any(j["job_id"] == enq["job_id"] and j["state"] == "cancelled"
               for j in cancelled["cancelled_render_jobs"])
    rows = sb.SessionLocal()
    try:
        row = rows.query(CinemaStoryboardRenderJob).filter(
            CinemaStoryboardRenderJob.job_id == enq["job_id"]
        ).one()
        assert row.state == "cancelled"
    finally:
        rows.close()
    with pytest.raises(sb.StoryboardError) as ei:
        sb.enqueue_render(
            project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
            profile="draft", task_id=approve_task,
        )
    assert ei.value.code == "APPROVAL_REQUIRED"
    assert len(fake_bridge["enqueue"]) == 1


def _stronger_arc_camera() -> dict:
    return {
        "preset": "arc", "target": "satellite_core",
        "start": {"radius_u": 4.8, "azimuth_deg": -10.0, "elevation_deg": 15.0, "fov_deg": 40.0},
        "end": {"radius_u": 4.8, "azimuth_deg": 90.0, "elevation_deg": 15.0, "fov_deg": 40.0},
        "easing": "smoothstep",
    }


def _revise_camera_and_approve(project_id: str):
    edit_task = _task("Сделай облёт второго плана шире")
    _team(edit_task, project_id)
    revised = sb.revise_shot(
        project_id, revision=1, shot_id="reveal_purpose",
        patch={"camera": _stronger_arc_camera()}, task_id=edit_task,
        reason="облёт второго плана шире",
    )
    approve2 = _task("Одобряю версию 2")
    sb.approve_revision(
        project_id, revision=2, storyboard_hash=revised["storyboard_hash"], task_id=approve2,
    )
    return revised, approve2


def test_p62_review_allows_idempotent_repeat_and_preview(fake_bridge):
    """draft succeeded → get(review) → повтор draft (idempotent) → preview (новая постановка)."""
    project_id, saved, approve_task, task_id = _approved_project()
    draft = sb.enqueue_render(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
        profile="draft", task_id=approve_task,
    )
    assert len(fake_bridge["enqueue"]) == 1
    fake_bridge["status"][draft["job_id"]]["state"] = "succeeded"
    fake_bridge["status"][draft["job_id"]]["frames_done"] = 90
    info = sb.get_project(project_id)
    assert info["project"]["status"] == "review"

    again = sb.enqueue_render(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
        profile="draft", task_id=approve_task,
    )
    assert again["ok"] is True and again["idempotent"] is True
    assert again["job_id"] == draft["job_id"] and again["render_jobs_started"] == 0
    assert len(fake_bridge["enqueue"]) == 1

    preview = sb.enqueue_render(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
        profile="preview", task_id=approve_task,
    )
    assert preview["ok"] is True and preview["render_jobs_started"] == 1
    assert preview["profile"] == "preview" and preview["job_id"] != draft["job_id"]
    assert len(fake_bridge["enqueue"]) == 2
    assert fake_bridge["enqueue"][1]["profile"] == "preview"
    after_preview = sb.get_project(project_id)
    assert after_preview["project"]["status"] == "rendering"
    states = {j["job_id"]: j["state"] for j in after_preview["render_jobs"]}
    assert states[draft["job_id"]] == "succeeded"
    assert states[preview["job_id"]] == "queued"

    fake_bridge["status"][preview["job_id"]]["state"] = "succeeded"
    info_ready = sb.get_project(project_id)
    assert info_ready["project"]["status"] == "review"
    preview_again = sb.enqueue_render(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
        profile="preview", task_id=approve_task,
    )
    assert preview_again["idempotent"] is True
    assert preview_again["job_id"] == preview["job_id"]
    assert len(fake_bridge["enqueue"]) == 2

    with pytest.raises(sb.StoryboardError) as ei:
        sb.enqueue_render(
            project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
            profile="final", task_id=approve_task,
        )
    assert ei.value.code == "FINAL_REQUIRES_SEPARATE_APPROVAL"
    assert len(fake_bridge["enqueue"]) == 2


@pytest.mark.parametrize("current_state", ["queued", "running", "failed"])
def test_p62_current_revision_state_ignores_old_succeeded(fake_bridge, current_state):
    """Старый succeeded не переводит проект в review, пока текущая revision не готова."""
    project_id, saved1, approve_task, task_id = _approved_project()
    draft1 = sb.enqueue_render(
        project_id, revision=1, storyboard_hash=saved1["storyboard_hash"],
        profile="draft", task_id=approve_task,
    )
    fake_bridge["status"][draft1["job_id"]]["state"] = "succeeded"
    assert sb.get_project(project_id)["project"]["status"] == "review"

    revised, approve2 = _revise_camera_and_approve(project_id)
    draft2 = sb.enqueue_render(
        project_id, revision=2, storyboard_hash=revised["storyboard_hash"],
        profile="draft", task_id=approve2,
    )
    fake_bridge["status"][draft2["job_id"]]["state"] = current_state
    info = sb.get_project(project_id)
    assert info["project"]["current_revision"] == 2
    assert info["project"]["status"] == "rendering", (current_state, info["project"])
    states = {j["job_id"]: j["state"] for j in info["render_jobs"]}
    assert states[draft1["job_id"]] == "succeeded"
    assert states[draft2["job_id"]] == current_state

    old_info = sb.get_project(project_id, revision=1)
    assert old_info["project"]["status"] == "rendering"
    assert old_info["render_jobs"] and all(j["revision"] == 1 for j in old_info["render_jobs"])
    with pytest.raises(sb.StoryboardError) as ei:
        sb.enqueue_render(
            project_id, revision=1, storyboard_hash=saved1["storyboard_hash"],
            profile="draft", task_id=approve2,
        )
    assert ei.value.code == "APPROVAL_REQUIRED"
    assert len(fake_bridge["enqueue"]) == 2


def test_p62_control_succeeded_alone_does_not_finish_review(fake_bridge):
    project_id, saved, approve_task, task_id = _approved_project()
    control = sb.enqueue_render(
        project_id, revision=1, storyboard_hash=saved["storyboard_hash"],
        profile="control", task_id=approve_task,
    )
    fake_bridge["status"][control["job_id"]]["state"] = "succeeded"
    info = sb.get_project(project_id)
    assert info["project"]["status"] == "rendering"
    assert info["render_jobs"][0]["state"] == "succeeded"
    assert info["render_jobs"][0]["profile"] == "control"
