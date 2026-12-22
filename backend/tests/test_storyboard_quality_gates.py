"""P6.4: жёсткие детерминированные гейты качества и сравнение версий."""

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
    CinemaStoryboardPreview,
    CinemaStoryboardProject,
    CinemaStoryboardQualityCheck,
    CinemaStoryboardRenderJob,
    CinemaStoryboardRevision,
    CinemaStoryboardUsage,
    CinemaStoryboardUserPolicy,
)
from services import storyboard as sb
from services import storyboard_quality as q

EXAMPLE = json.loads(sb.EXAMPLE_PATH.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _clean_quality_tables():
    sb.ensure_tables()
    db = sb.SessionLocal()
    try:
        for model in (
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
            title="quality gate test",
            status="running",
            task_type="agent_run",
            query=query,
        )
        db.add(task)
        db.commit()
        return task.id
    finally:
        db.close()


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


def _save(project_id: str, task_id: str, payload: dict):
    return sb.save_revision(
        project_id,
        task_id=task_id,
        logline=payload["logline"],
        visual_intent=payload["visual_intent"],
        shots=payload["shots"],
        audio=payload["audio"],
        unresolved_constraints=payload["unresolved_constraints"],
    )


def _new_project(task_query: str = "Придумайте 15-секундный ролик") -> tuple[str, str]:
    task_id = _task(task_query)
    started = sb.start_project("15-секундный ролик про спутник", task_id=task_id)
    project_id = started["project_id"]
    _team_contribute(project_id, task_id)
    _record_coordinator_usage(task_id)
    return task_id, project_id


def _dolly_cam(start_r: float, end_r: float) -> dict:
    pose = {"radius_u": start_r, "azimuth_deg": -10.0, "elevation_deg": 15.0, "fov_deg": 40.0}
    end = dict(pose, radius_u=end_r)
    return {
        "preset": "dolly",
        "target": "satellite_core",
        "start": pose,
        "end": end,
        "easing": "smoothstep",
    }


def _arc_cam(start_az: float, end_az: float, radius: float = 5.5) -> dict:
    pose = {"radius_u": radius, "azimuth_deg": start_az, "elevation_deg": 18.0, "fov_deg": 42.0}
    return {
        "preset": "arc",
        "target": "satellite_core",
        "start": pose,
        "end": dict(pose, azimuth_deg=end_az),
        "easing": "smoothstep",
    }


def _e2e_payload() -> dict:
    p = _payload()
    p["logline"] = "Камера подбирается к детали спутника, раскрывает назначение и масштаб Земли."
    p["shots"] = [
        {
            "shot_id": "sh1_detail_intrigue",
            "purpose": "Интрига: приближение к детали спутника",
            "duration_ms": 3500,
            "shot_size": "close_up",
            "camera": _dolly_cam(4.6, 3.0),
            "lighting": {"key_intensity": 0.8, "key_direction_deg": 120.0},
            "transition": "cut",
        },
        {
            "shot_id": "sh2_purpose_reveal",
            "purpose": "Раскрытие назначения дугой вокруг ядра",
            "duration_ms": 4000,
            "shot_size": "medium",
            "camera": _arc_cam(-30.0, 66.0, radius=5.2),
            "lighting": {"key_intensity": 1.15, "key_direction_deg": 60.0},
            "transition": "cut",
        },
        {
            "shot_id": "sh3_scale_earth",
            "purpose": "Масштаб Земли: отдаление от лимба",
            "duration_ms": 4500,
            "shot_size": "wide",
            "camera": _dolly_cam(6.0, 9.6),
            "lighting": {"key_intensity": 1.3, "key_direction_deg": 300.0},
            "transition": "cut",
        },
        {
            "shot_id": "sh4_final",
            "purpose": "Финальная точка: статичный масштаб Земли",
            "duration_ms": 3000,
            "shot_size": "extreme_wide",
            "camera": {
                "preset": "static",
                "target": "earth_limb",
                "start": {"radius_u": 9.6, "azimuth_deg": -10.0, "elevation_deg": 15.0, "fov_deg": 40.0},
                "end": {"radius_u": 9.6, "azimuth_deg": -10.0, "elevation_deg": 15.0, "fov_deg": 40.0},
                "easing": "smoothstep",
            },
            "lighting": {"key_intensity": 1.3, "key_direction_deg": 300.0},
            "transition": "cut",
        },
    ]
    return p


def test_explicit_motion_not_substituted_and_user_permission_lifts_gate():
    """Сценарий e2e: просили приближение; нельзя заменить облётом ради зелёных метрик."""
    task_id, project_id = _new_project()
    _save(project_id, task_id, _e2e_payload())

    e2e_query = (
        f"Сделай план 2 проекта {project_id} спокойнее и темнее: очень медленное приближение, "
        "почти статичное, и снизь ключевой свет. Общую длительность 15 секунд сохрани, "
        "остальные планы не меняй."
    )
    edit_task = _task(e2e_query)
    _team_contribute(project_id, edit_task, roles=("cinema_cinematographer",))
    _record_coordinator_usage(edit_task)
    # Точно как в e2e: dolly 5.2→4.16 (20%, порог соблюдён), но план 1 тоже dolly_in.
    dolly_attempt = {
        "camera": _dolly_cam(5.2, 4.16),
        "lighting": {"key_intensity": 0.9, "key_direction_deg": 60.0},
    }
    with pytest.raises(sb.StoryboardError) as ei:
        sb.revise_shot(
            project_id, revision=1, shot_id="sh2_purpose_reveal",
            patch=dolly_attempt, task_id=edit_task, reason="спокойнее и темнее",
        )
    err = ei.value
    assert err.code == "ADJACENT_MOTION_REPEAT"
    assert err.details["requires_user_decision"] is True
    assert err.details["retryable"] is False and err.retryable is False
    assert err.details["user_constraints"][0]["required_motion"] == "dolly_in"
    assert err.details["user_constraints"][0]["near_static"] is True
    conflict = err.details["errors"][0]
    assert conflict["requires_user_decision"] is True
    assert conflict["options"] and any("разреш" in opt for opt in conflict["options"])

    # Подмена на arc 20° (как сделал режиссёр в e2e) запрещена кодом.
    substitute_task = _task(e2e_query)
    _team_contribute(project_id, substitute_task, roles=("cinema_cinematographer",))
    _record_coordinator_usage(substitute_task)
    with pytest.raises(sb.StoryboardError) as ei2:
        sb.revise_shot(
            project_id, revision=1, shot_id="sh2_purpose_reveal",
            patch={"camera": _arc_cam(-30.0, -10.0, radius=5.2),
                   "lighting": {"key_intensity": 0.9, "key_direction_deg": 150.0}},
            task_id=substitute_task, reason="облёт 20°",
        )
    assert ei2.value.code == "USER_MOTION_CONSTRAINT_VIOLATION"
    assert ei2.value.details["user_constraints"][0]["required_motion"] == "dolly_in"

    # Явное разрешение пользователя снимает оба правила кодом: weak motion и adjacent repeat.
    permission_task = _task(
        "Сделай план 2 спокойнее и темнее: медленное приближение, почти статичное, "
        "ключевой свет 0.9. Разрешаю исключение: два приближения подряд и "
        "почти статичное движение ниже порога."
    )
    _team_contribute(project_id, permission_task, roles=("cinema_cinematographer",))
    _record_coordinator_usage(permission_task)
    revised = sb.revise_shot(
        project_id, revision=1, shot_id="sh2_purpose_reveal",
        patch={"camera": _dolly_cam(5.2, 4.5),
               "lighting": {"key_intensity": 0.9, "key_direction_deg": 60.0}},
        task_id=permission_task, reason="спокойнее и темнее по разрешению пользователя",
    )
    assert revised["revision"] == 2
    gate = revised["quality_gate"]
    overrides = gate["gate_overrides"]
    assert overrides["explicit"] is True
    assert overrides["allow_adjacent_repeat"] is True
    assert overrides["allow_weak_motion"] is True
    applied_rules = {item["rule"] for item in gate["overrides_applied"]}
    assert {"adjacent_motion_repeat", "motion_too_weak"} <= applied_rules
    assert gate["metrics"]["min_dolly_relative_change"] < q.MIN_DOLLY_RELATIVE_CHANGE
    assert gate["metrics"]["adjacent_repeat_count"] == 1
    assert gate["user_constraints"][0]["required_motion"] == "dolly_in"


def test_user_constraints_and_permission_persist_across_tasks():
    task_id, project_id = _new_project()
    _save(project_id, task_id, _e2e_payload())

    # Задача 1: явно задаём приближение плану 2 и разрешаем weak/adjacent.
    task1 = _task(
        "Сделай план 2 спокойнее и темнее: медленное приближение, почти статичное, "
        "ключевой свет 0.9. Разрешаю исключение: два приближения подряд и "
        "почти статичное движение ниже порога."
    )
    _team_contribute(project_id, task1, roles=("cinema_cinematographer",))
    _record_coordinator_usage(task1)
    revised = sb.revise_shot(
        project_id, revision=1, shot_id="sh2_purpose_reveal",
        patch={"camera": _dolly_cam(5.2, 4.5),
               "lighting": {"key_intensity": 0.9, "key_direction_deg": 60.0}},
        task_id=task1, reason="спокойнее и темнее",
    )
    assert revised["revision"] == 2

    # Задача 2: правим ДРУГОЙ план, без повторения требования/разрешения.
    task2 = _task("Сделай план 3 длиннее на 500 мс, остальные планы не меняй")
    _team_contribute(project_id, task2, roles=("cinema_editor_sound",))
    _record_coordinator_usage(task2)
    revised2 = sb.revise_shot(
        project_id, revision=2, shot_id="sh3_scale_earth",
        patch={"duration_ms": 5000},
        redistributions={"sh4_final": {"duration_ms": 2500}},
        task_id=task2, reason="план 3 длиннее",
    )
    assert revised2["revision"] == 3
    gate2 = revised2["quality_gate"]
    # Требование плана 2 и разрешение сохранились в проекте.
    assert gate2["user_constraints"][0]["shot_id"] == "sh2_purpose_reveal"
    assert gate2["user_constraints"][0]["required_motion"] == "dolly_in"
    assert gate2["gate_overrides"]["allow_weak_motion"] is True
    assert gate2["gate_overrides"]["allow_adjacent_repeat"] is True
    applied = {item["rule"] for item in gate2["overrides_applied"]}
    assert {"motion_too_weak", "adjacent_motion_repeat"} <= applied

    # Задача 3: без упоминания движения пытаемся подменить план 2 на облёт —
    # сохранённое требование приближения должно отклонить.
    task3 = _task("Сделай план 2 короче на 500 мс, остальные планы не меняй")
    _team_contribute(project_id, task3, roles=("cinema_editor_sound",))
    _record_coordinator_usage(task3)
    with pytest.raises(sb.StoryboardError) as ei:
        sb.revise_shot(
            project_id, revision=3, shot_id="sh2_purpose_reveal",
            patch={"camera": _arc_cam(-30.0, -10.0, radius=5.2), "duration_ms": 3500},
            redistributions={"sh3_scale_earth": {"duration_ms": 5500}},
            task_id=task3, reason="изменить план 2",
        )
    assert ei.value.code == "USER_MOTION_CONSTRAINT_VIOLATION"
    assert ei.value.details["current_revision_preserved"] == 3
    db = sb.SessionLocal()
    try:
        policy = db.query(CinemaStoryboardUserPolicy).filter_by(project_id=project_id).one()
        assert "sh2_purpose_reveal" in policy.constraints_json
        assert policy.overrides_json
    finally:
        db.close()


def test_negated_permission_does_not_grant_exception():
    neg = q.parse_gate_overrides(
        "Не разрешаю исключение: два приближения подряд и почти статичное движение ниже порога."
    )
    assert neg["explicit"] is False
    assert neg["allow_adjacent_repeat"] is False
    assert neg["allow_weak_motion"] is False
    assert neg["deny_adjacent_repeat"] is True
    assert neg["deny_weak_motion"] is True
    assert neg["denials"]

    task_id, project_id = _new_project()
    _save(project_id, task_id, _e2e_payload())
    task = _task(
        "Не разрешаю исключение: два приближения подряд. Сделай план 2 спокойнее: "
        "медленное приближение, почти статичное, ключевой свет 0.9."
    )
    _team_contribute(project_id, task, roles=("cinema_cinematographer",))
    _record_coordinator_usage(task)
    with pytest.raises(sb.StoryboardError) as ei:
        sb.revise_shot(
            project_id, revision=1, shot_id="sh2_purpose_reveal",
            patch={"camera": _dolly_cam(5.2, 4.5),
                   "lighting": {"key_intensity": 0.9, "key_direction_deg": 60.0}},
            task_id=task, reason="спокойнее",
        )
    codes = {e.get("code") for e in ei.value.details["errors"]}
    assert "MOTION_TOO_WEAK" in codes
    assert "ADJACENT_MOTION_REPEAT" in codes
    assert ei.value.details["gate_overrides"]["allow_weak_motion"] is False
    assert ei.value.details["gate_overrides"]["allow_adjacent_repeat"] is False


def test_forbidden_arc_is_not_parsed_as_required_arc_and_rejects_arc():
    shots = _e2e_payload()["shots"]
    assert q.parse_motion_constraints("Не делай облёт в плане 2", shots, target_shot_id="sh2_purpose_reveal") == []
    prohibitions = q.parse_motion_prohibitions("Не делай облёт в плане 2", shots)
    assert prohibitions and prohibitions[0]["forbidden_motion"] == "arc"

    task_id, project_id = _new_project()
    _save(project_id, task_id, _e2e_payload())
    task = _task("Не делай облёт в плане 2: сделай план 2 длиннее на 500 мс")
    _team_contribute(project_id, task, roles=("cinema_editor_sound",))
    _record_coordinator_usage(task)
    with pytest.raises(sb.StoryboardError) as ei:
        sb.revise_shot(
            project_id, revision=1, shot_id="sh2_purpose_reveal",
            patch={"duration_ms": 4500},
            redistributions={"sh4_final": {"duration_ms": 2500}},
            task_id=task, reason="длиннее, без облёта",
        )
    assert ei.value.code == "USER_MOTION_CONSTRAINT_VIOLATION"
    assert ei.value.details["errors"][0]["constraint_kind"] == "prohibition"
    assert "arc" in ei.value.details["errors"][0]["forbidden_motions"]

    # Запрет сохраняется и в следующей задаче без повторения «не делай облёт».
    task2 = _task("Сделай план 2 ещё длиннее на 500 мс")
    _team_contribute(project_id, task2, roles=("cinema_editor_sound",))
    _record_coordinator_usage(task2)
    with pytest.raises(sb.StoryboardError) as ei2:
        sb.revise_shot(
            project_id, revision=1, shot_id="sh2_purpose_reveal",
            patch={"duration_ms": 5000},
            redistributions={"sh4_final": {"duration_ms": 2000}},
            task_id=task2, reason="ещё длиннее",
        )
    assert ei2.value.code == "USER_MOTION_CONSTRAINT_VIOLATION"


def test_explicit_static_conflict_and_permission():
    task_id, project_id = _new_project()
    _save(project_id, task_id, _e2e_payload())
    edit_task = _task("Сделай план 3 статичным, остальные планы не меняй")
    _team_contribute(project_id, edit_task, roles=("cinema_cinematographer",))
    _record_coordinator_usage(edit_task)
    static_camera = {
        "preset": "static",
        "target": "earth_limb",
        "start": {"radius_u": 9.6, "azimuth_deg": -10.0, "elevation_deg": 15.0, "fov_deg": 40.0},
        "end": {"radius_u": 9.6, "azimuth_deg": -10.0, "elevation_deg": 15.0, "fov_deg": 40.0},
        "easing": "smoothstep",
    }
    with pytest.raises(sb.StoryboardError) as ei:
        sb.revise_shot(
            project_id, revision=1, shot_id="sh3_scale_earth",
            patch={"camera": static_camera}, task_id=edit_task, reason="статичный план 3",
        )
    assert ei.value.code in ("ADJACENT_MOTION_REPEAT", "INSUFFICIENT_MOTION")
    assert ei.value.details["requires_user_decision"] is True
    assert ei.value.details["user_constraints"][0]["required_motion"] == "static"
    # Подмена static на arc ради гейта запрещена.
    wrong_task = _task("Сделай план 3 статичным")
    _team_contribute(project_id, wrong_task, roles=("cinema_cinematographer",))
    _record_coordinator_usage(wrong_task)
    with pytest.raises(sb.StoryboardError) as ei2:
        sb.revise_shot(
            project_id, revision=1, shot_id="sh3_scale_earth",
            patch={"camera": _arc_cam(-10.0, 25.0, radius=9.6)},
            task_id=wrong_task, reason="облёт вместо static",
        )
    assert ei2.value.code == "USER_MOTION_CONSTRAINT_VIOLATION"
    # Явное разрешение пользователя разрешает два static подряд.
    perm_task = _task("Сделай план 3 статичным. Разрешаю два статичных плана подряд.")
    _team_contribute(project_id, perm_task, roles=("cinema_cinematographer",))
    _record_coordinator_usage(perm_task)
    revised = sb.revise_shot(
        project_id, revision=1, shot_id="sh3_scale_earth",
        patch={"camera": static_camera}, task_id=perm_task, reason="static по разрешению",
    )
    assert revised["revision"] == 2
    assert revised["quality_gate"]["gate_overrides"]["allow_many_static"] is True
    assert revised["quality_gate"]["gate_overrides"]["allow_adjacent_repeat"] is True


def test_quality_gate_rejects_weak_dolly_and_stops_after_max_rounds():
    task_id, project_id = _new_project()
    p = _payload()
    # 9.5 -> 10.0 u: контрактный минимум 0.25 пройден, но относительное изменение лишь 5.26%.
    p["shots"][2]["camera"] = _dolly_cam(9.5, 10.0)
    for expected_round in (1, 2, 3):
        with pytest.raises(sb.StoryboardError) as ei:
            _save(project_id, task_id, p)
        err = ei.value
        assert err.code == "MOTION_TOO_WEAK"
        assert err.details["quality_gate_failed"] is True
        assert err.details["rework_round"] == expected_round
        assert err.details["max_rework_rounds"] == 3
        assert err.details["retryable"] is (expected_round < 3)
        assert err.retryable is (expected_round < 3)
        codes = {e["code"] for e in err.details["errors"]}
        assert "MOTION_TOO_WEAK" in codes
        if expected_round == 3:
            assert err.details["rework_exhausted"] is True
            assert "исчерпаны" in err.message
    db = sb.SessionLocal()
    try:
        assert db.query(CinemaStoryboardRevision).filter_by(project_id=project_id).count() == 0
        assert db.query(CinemaStoryboardQualityCheck).filter_by(project_id=project_id).count() == 3
        project = db.query(CinemaStoryboardProject).filter_by(id=project_id).one()
        assert project.current_revision is None
    finally:
        db.close()


def test_quality_gate_rejects_adjacent_same_motion_and_low_key_light():
    shots = _payload()["shots"]
    shots[0]["camera"] = _dolly_cam(4.0, 3.0)   # 25% in
    shots[1]["camera"] = _dolly_cam(5.0, 4.0)   # 20% in — проходит минимум, но повтор соседа
    shots[2]["camera"] = _arc_cam(-20.0, 50.0)
    for shot in shots:
        shot["lighting"]["key_intensity"] = 1.0
    ev = q.evaluate_storyboard_quality(shots)
    assert ev["ok"] is False
    codes = [e["code"] for e in ev["errors"]]
    assert "ADJACENT_MOTION_REPEAT" in codes
    assert "MOTION_TOO_WEAK" not in codes
    assert ev["metrics"]["adjacent_repeat_count"] == 1

    # Та же история через save_revision: верхний код ошибки — повтор движения.
    task_id, project_id = _new_project()
    p = _payload()
    p["shots"] = shots
    with pytest.raises(sb.StoryboardError) as ei:
        _save(project_id, task_id, p)
    assert ei.value.code == "ADJACENT_MOTION_REPEAT"

    # Порог яркости ключевого света — до рендера.
    lit_shots = _payload()["shots"]
    lit_shots[1]["lighting"]["key_intensity"] = 0.4
    ev2 = q.evaluate_storyboard_quality(lit_shots)
    assert any(e["code"] == "LIGHTING_TOO_DARK" for e in ev2["errors"])


def test_quality_gate_rejects_too_many_static_plans():
    shots = _payload()["shots"]
    for i, shot in enumerate(shots):
        shot["camera"] = {
            "preset": "static",
            "target": "satellite_core",
            "start": {"radius_u": 4.0 + i, "azimuth_deg": -10.0, "elevation_deg": 15.0, "fov_deg": 40.0},
            "end": {"radius_u": 4.0 + i, "azimuth_deg": -10.0, "elevation_deg": 15.0, "fov_deg": 40.0},
            "easing": "smoothstep",
        }
    ev = q.evaluate_storyboard_quality(shots)
    assert ev["ok"] is False
    codes = {e["code"] for e in ev["errors"]}
    assert "INSUFFICIENT_MOTION" in codes
    assert "ADJACENT_MOTION_REPEAT" in codes


def test_version_comparison_allows_calmer_darker_within_thresholds():
    task_id, project_id = _new_project()
    saved = _save(project_id, task_id, _payload())
    assert saved["revision"] == 1

    edit_task = _task("Сделай второй план спокойнее и темнее")
    _team_contribute(project_id, edit_task, roles=("cinema_cinematographer",))
    _record_coordinator_usage(edit_task)
    # 25° >= порога 20° и key 0.65 >= порога 0.5: явная просьба «спокойнее/темнее»
    # выполняется, хотя метрики ниже предыдущих 75° и 1.1.
    softer_camera = _arc_cam(-20.0, 5.0, radius=5.5)
    revised = sb.revise_shot(
        project_id,
        revision=1,
        shot_id="reveal_purpose",
        patch={
            "camera": softer_camera,
            "lighting": {"key_intensity": 0.65, "key_direction_deg": 35.0},
        },
        task_id=edit_task,
        reason="спокойнее и темнее в пределах порогов",
    )
    assert revised["revision"] == 2
    gate = revised["quality_gate"]
    assert gate["ok"] is True
    assert gate["version_rule"] == "thresholds_only"
    assert gate["metric_regressions"]
    assert gate["previous_metrics"]["mean_motion_strength"] > gate["metrics"]["mean_motion_strength"]
    assert gate["previous_metrics"]["min_key_intensity"] > gate["metrics"]["min_key_intensity"]
    assert gate["metrics"]["min_arc_change_deg"] >= q.MIN_ARC_CHANGE_DEG
    assert gate["metrics"]["min_key_intensity"] >= q.MIN_KEY_INTENSITY

    db = sb.SessionLocal()
    try:
        project = db.query(CinemaStoryboardProject).filter_by(id=project_id).one()
        assert project.current_revision == 2
        assert db.query(CinemaStoryboardRevision).filter_by(project_id=project_id).count() == 2
    finally:
        db.close()


def test_version_comparison_blocks_threshold_violation_even_if_requested():
    task_id, project_id = _new_project()
    _save(project_id, task_id, _payload())
    edit_task = _task("Сделай второй план спокойнее")
    _team_contribute(project_id, edit_task, roles=("cinema_cinematographer",))
    _record_coordinator_usage(edit_task)
    # 5.0 -> 4.1 u: 18% < 20% — нарушение порога, а не просто снижение метрики.
    too_weak_camera = _dolly_cam(5.0, 4.1)
    with pytest.raises(sb.StoryboardError) as ei:
        sb.revise_shot(
            project_id,
            revision=1,
            shot_id="reveal_purpose",
            patch={"camera": too_weak_camera},
            task_id=edit_task,
            reason="спокойнее",
        )
    assert ei.value.code == "MOTION_TOO_WEAK"
    db = sb.SessionLocal()
    try:
        project = db.query(CinemaStoryboardProject).filter_by(id=project_id).one()
        assert project.current_revision == 1
        assert db.query(CinemaStoryboardRevision).filter_by(project_id=project_id).count() == 1
    finally:
        db.close()


def test_static_replacement_adjacent_to_static_is_rejected():
    """Старый static-сценарий правки сохранён как явная проверка нового запрета."""
    task_id, project_id = _new_project()
    _save(project_id, task_id, _payload())
    edit_task = _task("Сделай второй план статичным")
    _team_contribute(project_id, edit_task, roles=("cinema_cinematographer",))
    _record_coordinator_usage(edit_task)
    static_camera = {
        "preset": "static",
        "target": "satellite_core",
        "start": {"radius_u": 4.8, "azimuth_deg": -10.0, "elevation_deg": 15.0, "fov_deg": 40.0},
        "end": {"radius_u": 4.8, "azimuth_deg": -10.0, "elevation_deg": 15.0, "fov_deg": 40.0},
        "easing": "smoothstep",
    }
    with pytest.raises(sb.StoryboardError) as ei:
        sb.revise_shot(
            project_id, revision=1, shot_id="reveal_purpose",
            patch={"camera": static_camera}, task_id=edit_task,
            reason="статичная камера",
        )
    assert ei.value.code == "ADJACENT_MOTION_REPEAT"
    db = sb.SessionLocal()
    try:
        assert db.query(CinemaStoryboardRevision).filter_by(project_id=project_id).count() == 1
    finally:
        db.close()


def test_version_comparison_accepts_non_worse_revision_and_exposes_metrics():
    task_id, project_id = _new_project()
    _save(project_id, task_id, _payload())
    edit_task = _task("Сделай облёт второго плана шире")
    _team_contribute(project_id, edit_task, roles=("cinema_cinematographer",))
    _record_coordinator_usage(edit_task)
    revised = sb.revise_shot(
        project_id,
        revision=1,
        shot_id="reveal_purpose",
        patch={"camera": _arc_cam(-20.0, 90.0, radius=5.5)},
        task_id=edit_task,
        reason="шире",
    )
    assert revised["revision"] == 2
    assert revised["quality_gate"]["ok"] is True
    assert revised["quality_gate"]["metrics"]["mean_motion_strength"] >= (
        revised["quality_gate"]["previous_metrics"]["mean_motion_strength"]
    )
    assert revised["quality_gate"]["metric_regressions"] == []
    assert revised["quality_gate"]["errors"] == []


def test_qa_gate_blocks_dark_draft_and_allows_clean_manual_review():
    dark_report = {
        "verdict": "needs_fix",
        "thresholds": {"mean_luma_min": 18.0, "dark_luma": 15.0, "dark_fraction_max": 0.85},
        "integrity": {"ok": True},
        "exposure": {
            "ok": False,
            "aggregate": {"mean_luma_min": 9.27, "mean_luma_median": 67.59, "mean_luma_max": 82.82},
            "frames": [
                {"frame": 64, "status": "ok", "metrics": {"mean_luma": 9.2}},
                {"frame": 77, "status": "ok", "metrics": {"mean_luma": 10.1}},
            ],
        },
        "findings": [
            {"frame": 64, "defect": "underexposed", "severity": "major", "resolved": False},
            {"frame": 77, "defect": "underexposed", "severity": "major", "resolved": False},
        ],
    }
    gate = q.evaluate_qa_gate(dark_report)
    assert gate["ok"] is False
    assert gate["blocked"] is True
    assert gate["errors"][0]["code"] == "QA_TOO_DARK"
    assert gate["metrics"]["dark_frames"] == [64, 77]
    assert "тёмный кадр" in gate["note"]
    assert gate["metrics"]["required_mean_luma_min"] == 18.0

    clean_report = {
        "verdict": "manual_review_required",
        "thresholds": {"mean_luma_min": 18.0},
        "integrity": {"ok": True},
        "exposure": {
            "ok": True,
            "aggregate": {"mean_luma_min": 42.0, "mean_luma_median": 60.0, "mean_luma_max": 110.0},
            "frames": [{"frame": 1, "status": "ok", "metrics": {"mean_luma": 55.0}}],
        },
        "findings": [{"frame": 37, "defect": "possible_cut_or_jump", "severity": "minor", "resolved": False}],
    }
    clean = q.evaluate_qa_gate(clean_report)
    assert clean["ok"] is True and clean["blocked"] is False
    assert clean["errors"] == []

    # Старый кэш preview с тёмными кадрами тоже не становится ready (fallback-гейт).
    fallback = q.evaluate_qa_gate({
        "verdict": "needs_fix",
        "thresholds": {"mean_luma_min": 18.0},
        "integrity": {"ok": True},
        "exposure": {"ok": False, "aggregate": {}, "frames": []},
        "findings": [{"frame": 64, "defect": "underexposed", "severity": "major"}],
    })
    assert fallback["blocked"] is True


def test_llm_auto_rework_nudge_is_deterministic_and_stops_when_exhausted():
    from agent.llm_manager import LLMManager

    retry_result = json.dumps({
        "ok": False,
        "error": {
            "code": "MOTION_TOO_WEAK",
            "message": "слишком слабое движение",
            "details": {
                "quality_gate_failed": True,
                "errors": [{"code": "MOTION_TOO_WEAK", "message": "5% < 20%"}],
                "rework": {"round": 1, "max_rounds": 3, "retryable": True},
            },
        },
    }, ensure_ascii=False)
    nudge = LLMManager._quality_gate_retry_nudge(retry_result)
    assert nudge and "1/3" in nudge and "переделку" in nudge
    assert "осталось кругов: 2" in nudge

    exhausted_result = json.dumps({
        "ok": False,
        "error": {
            "code": "MOTION_TOO_WEAK",
            "message": "слишком слабое движение",
            "details": {
                "quality_gate_failed": True,
                "errors": [{"code": "MOTION_TOO_WEAK", "message": "5% < 20%"}],
                "rework": {"round": 3, "max_rounds": 3, "retryable": False, "exhausted": True},
            },
        },
    }, ensure_ascii=False)
    done = LLMManager._quality_gate_retry_nudge(exhausted_result)
    assert done and "исчерпаны" in done and "3/3" in done
