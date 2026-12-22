"""P6.4: детерминированные гейты качества раскадровки (без LLM).

Здесь только код и числа:
- минимальное изменение дистанции/угла на план;
- запрет одинакового движения в соседних планах;
- минимальная сила ключевого света;
- порог яркости по техническому QA-отчёту Cinema;
- сравнение метрик новой версии с предыдущей (регрессии запрещены).

Модуль не знает про БД и агентов: его функции чистые и тестируются отдельно.
"""

from __future__ import annotations

import math
import re
from typing import Any

# ── Пороги (единственный источник истины) ──────────────────────────
MIN_DOLLY_RELATIVE_CHANGE = 0.20  # |Δradius| / radius_start >= 20%
MIN_ARC_CHANGE_DEG = 20.0  # |Δazimuth| >= 20°
MIN_KEY_INTENSITY = 0.5  # минимальная сила ключевого света (relative)
MAX_REWORK_ROUNDS = 3  # максимум кругов автоматической переделки
DEFAULT_QA_MEAN_LUMA_MIN = 18.0
_EPS = 1e-9

QUALITY_ERROR_CODES = {
    "MOTION_TOO_WEAK",
    "ADJACENT_MOTION_REPEAT",
    "INSUFFICIENT_MOTION",
    "LIGHTING_TOO_DARK",
    "USER_MOTION_CONSTRAINT_VIOLATION",
    "VERSION_REGRESSION",
    "QA_TOO_DARK",
    "QA_INTEGRITY_FAILED",
    "QA_FINDINGS_MAJOR",
    "QA_VERDICT_NOT_PASS",
    "QA_BLOCKED",
    "REWORK_EXHAUSTED",
}

#: Явный тип движения из сообщения пользователя (не из LLM-причины).
_MOTION_WORDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("dolly_out", re.compile(r"отдалени|отдал[её]н|отъезд|отступа|удаля|увеличени[ея]\s+радиус|dolly\s*out", re.I)),
    ("dolly_in", re.compile(r"приближени|приближает|приближа|наезд|уменьшени[ея]\s+радиус|dolly\s*in", re.I)),
    ("dolly", re.compile(r"\bdolly\b", re.I)),
    ("arc", re.compile(r"обл[её]т|облет|дуг[аеуи]|по\s+дуге|\barc\b", re.I)),
    ("static", re.compile(r"статичн|неподвижн|\bstatic\b|без\s+движени", re.I)),
)
_NEAR_STATIC_RE = re.compile(
    r"почти\s+статич|почти\s+неподвиж|едва\s+заметн|минимальн\w*\s+движени|"
    r"очень\s+медленн|медленн\w*\s+(?:приближ|движени)",
    re.I,
)
_PLAN_NUMBER_RE = re.compile(r"(?<!\w)(?:план|кадр|shot|шот)\s*№?\s*(\d+)(?!\w)", re.I)
_PERMISSION_WORD_RE = re.compile(
    r"(?<!\w)(?:разрешаю|разрешить|разреши|допускаю|допустимо|разрешено|снимаю|можно)\b",
    re.I,
)
_NEGATED_PERMISSION_RE = re.compile(
    r"(?:не\s+разрешаю|не\s+допускаю|запрещ|нельзя|не\s+можно)", re.I
)
_ADJACENT_PERMISSION_RE = re.compile(
    r"одинаков\w*\s+движени|повтор\w*\s+движени|"
    r"два\s+(?:приближени|отдалени|обл[её]та|дуг|статичн)|"
    r"подряд|соседн\w*\s+план|одинаков\w*\s+при[её]м",
    re.I,
)
_WEAK_PERMISSION_RE = re.compile(
    r"слаб\w*\s+движени|почти\s+статич|почти\s+неподвиж|ниже\s+порог|"
    r"меньше\s+20|отступить\s+от\s+порог|наруш\w*\s+порог|медленн\w*\s+движени|"
    r"минимальн\w*\s+движени|едва\s+заметн",
    re.I,
)
_LIGHT_PERMISSION_RE = re.compile(r"т[её]мн|приглуш|слаб\w*\s+свет|свет\w*\s+ниже", re.I)
_STATIC_WORD_RE = re.compile(r"статичн|неподвижн|\bstatic\b", re.I)
_GENERIC_EXCEPTION_RE = re.compile(r"исключени|наруш|отступ|игнорир|ослабить\s+гейт|\bгейт\b|правил", re.I)
_MOTION_ANY_RE = re.compile(
    r"приближ|отдал|обл[её]т|дуг|статичн|неподвижн|dolly|arc|static|движени",
    re.I,
)
_MOTION_PROHIBITION_RE = re.compile(
    r"(?:не\s+(?:делай|делайте|используй|используйте|ставь|ставьте|надо|нужен|нужна|"
    r"нужно|хочу|хотим|должен|должна|должно|применяй|применяйте|добавляй|добавляйте)|"
    r"без|запрещ\w*|исключи\w*|убери\w*|избег\w*)",
    re.I,
)


def _detect_motion_type(text: str) -> str | None:
    """Определить явно запрошенный тип движения; движение важнее «почти статично»."""
    found: list[tuple[int, str]] = []
    for kind, pattern in _MOTION_WORDS:
        for match in pattern.finditer(text or ""):
            found.append((match.start(), kind))
    if not found:
        return None
    moving = [item for item in found if item[1] != "static"]
    if moving:
        # dolly_in/dolly_out точнее, чем общее dolly на той же позиции
        moving.sort(key=lambda item: (item[0], 0 if item[1] in ("dolly_in", "dolly_out", "arc") else 1))
        return moving[0][1]
    return found[0][1]


def parse_motion_constraints(
    text: str,
    shots: list[dict[str, Any]],
    *,
    target_shot_id: str | None = None,
) -> list[dict[str, Any]]:
    """Выделить явные требования пользователя к движению конкретного плана.

    Источник — только реальное сообщение пользователя (AgentTask.query), не `reason`
    LLM. Возвращает список {shot_id, shot_index, required_motion, near_static, evidence}.
    """
    raw = str(text or "").strip()
    if not raw or not shots:
        return []
    shot_ids = [str(s.get("shot_id") or "") for s in shots]
    constraints: dict[str, dict[str, Any]] = {}
    sentences = [part.strip() for part in re.split(r"[.!?\n;]+", raw) if part.strip()]
    if not sentences:
        sentences = [raw]
    for sentence in sentences:
        # «не делай облёт» — это запрет, а не положительное требование облёта.
        if _MOTION_PROHIBITION_RE.search(sentence):
            continue
        targets: list[int] = []
        for match in _PLAN_NUMBER_RE.finditer(sentence):
            try:
                idx = int(match.group(1)) - 1
            except ValueError:
                continue
            if 0 <= idx < len(shots):
                targets.append(idx)
        low_sentence = sentence.lower()
        for idx, sid in enumerate(shot_ids):
            if sid and sid.lower() in low_sentence and idx not in targets:
                targets.append(idx)
        motion = _detect_motion_type(sentence)
        if motion is None:
            # «план 2» в одном предложении, движение — в следующем/после двоеточия
            motion = _detect_motion_type(raw)
        if motion is None:
            continue
        if not targets and target_shot_id and target_shot_id in shot_ids:
            targets = [shot_ids.index(target_shot_id)]
        if not targets:
            continue
        # Если в предложении один тип движения и несколько целей — берём ближайшую к слову
        chosen_targets = targets
        if len(targets) > 1:
            match_pos = None
            for kind, pattern in _MOTION_WORDS:
                m = pattern.search(sentence)
                if m:
                    match_pos = m.start()
                    break
            if match_pos is not None:
                nearest = None
                best = 10_000
                for idx in targets:
                    sid = shot_ids[idx]
                    pos = low_sentence.find(sid.lower()) if sid else -1
                    if pos < 0:
                        # номер плана
                        plan_m = re.search(rf"(?:план|кадр|shot|шот)\s*№?\s*{idx + 1}(?!\d)", low_sentence)
                        pos = plan_m.start() if plan_m else 0
                    dist = abs(pos - match_pos)
                    if dist < best:
                        best = dist
                        nearest = idx
                chosen_targets = [nearest] if nearest is not None else [targets[0]]
        for idx in chosen_targets:
            sid = shot_ids[idx]
            if not sid or sid in constraints:
                continue
            constraints[sid] = {
                "shot_id": sid,
                "shot_index": idx,
                "required_motion": motion,
                "near_static": bool(_NEAR_STATIC_RE.search(sentence) or _NEAR_STATIC_RE.search(raw)),
                "evidence": sentence[:300],
                "source": "user_task_query",
            }
    return list(constraints.values())


def parse_motion_prohibitions(
    text: str,
    shots: list[dict[str, Any]],
    *,
    target_shot_id: str | None = None,
) -> list[dict[str, Any]]:
    """Явные запреты движения: «не делай облёт», «без приближения», «не ставь static».

    Источник — только AgentTask.query. Возвращает список с `forbidden_motion`.
    """
    raw = str(text or "").strip()
    if not raw or not shots:
        return []
    shot_ids = [str(s.get("shot_id") or "") for s in shots]
    out: dict[str, dict[str, Any]] = {}
    for sentence in [p.strip() for p in re.split(r"[.!?\n;]+", raw) if p.strip()]:
        if not _MOTION_PROHIBITION_RE.search(sentence):
            continue
        motion = _detect_motion_type(sentence)
        if motion is None:
            continue
        targets: list[int] = []
        for match in _PLAN_NUMBER_RE.finditer(sentence):
            try:
                idx = int(match.group(1)) - 1
            except ValueError:
                continue
            if 0 <= idx < len(shots) and idx not in targets:
                targets.append(idx)
        low = sentence.lower()
        for idx, sid in enumerate(shot_ids):
            if sid and sid.lower() in low and idx not in targets:
                targets.append(idx)
        if not targets and target_shot_id and target_shot_id in shot_ids:
            targets = [shot_ids.index(target_shot_id)]
        if not targets:
            # общий запрет без номера плана: применяем ко всем планам
            targets = list(range(len(shots)))
        for idx in targets:
            sid = shot_ids[idx]
            if not sid:
                continue
            existing = out.get(sid)
            if existing:
                if motion not in existing["forbidden_motions"]:
                    existing["forbidden_motions"].append(motion)
            else:
                out[sid] = {
                    "shot_id": sid,
                    "shot_index": idx,
                    "forbidden_motion": motion,
                    "forbidden_motions": [motion],
                    "negative": True,
                    "evidence": sentence[:300],
                    "source": "user_task_query",
                }
    return list(out.values())


def parse_gate_overrides(text: str) -> dict[str, Any]:
    """Явное разрешение/запрет пользователя для правил гейта (только AgentTask.query).

    «Разрешаю исключение...» выставляет allow_*; «Не разрешаю...» выставляет deny_*,
    чтобы более позднее сообщение могло снять ранее выданное разрешение.
    """
    result: dict[str, Any] = {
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
    raw = str(text or "").strip()
    if not raw:
        return result
    for sentence in re.split(r"[.!?\n]+", raw):
        sentence = sentence.strip()
        if not sentence or "?" in sentence:
            continue
        if not _PERMISSION_WORD_RE.search(sentence):
            continue
        low = sentence.lower()
        adjacent = bool(_ADJACENT_PERMISSION_RE.search(low))
        weak = bool(_WEAK_PERMISSION_RE.search(low))
        static = bool(_STATIC_WORD_RE.search(low))
        light = bool(_LIGHT_PERMISSION_RE.search(low))
        generic = bool(_GENERIC_EXCEPTION_RE.search(low))
        if not (adjacent or weak or static or light or generic):
            continue
        motion_any = bool(_MOTION_ANY_RE.search(low))
        negated = bool(_NEGATED_PERMISSION_RE.search(sentence))
        if negated:
            result["denials"].append(sentence[:300])
            if adjacent or (generic and motion_any):
                result["deny_adjacent_repeat"] = True
            if weak or (static and generic) or (generic and motion_any and not static):
                result["deny_weak_motion"] = True
            if static:
                result["deny_many_static"] = True
                result["deny_adjacent_repeat"] = True
            if light:
                result["deny_low_light"] = True
            if generic and not (adjacent or weak or static or light):
                result["deny_weak_motion"] = True
                result["deny_adjacent_repeat"] = True
                result["deny_many_static"] = True
                result["deny_low_light"] = True
            continue
        result["explicit"] = True
        if adjacent or (generic and motion_any):
            result["allow_adjacent_repeat"] = True
        if weak or (static and generic) or (generic and motion_any and not static):
            result["allow_weak_motion"] = True
        if static:
            result["allow_many_static"] = True
            result["allow_adjacent_repeat"] = True
        if light:
            result["allow_low_light"] = True
        if generic and not (adjacent or weak or static or light):
            result["allow_weak_motion"] = True
            result["allow_adjacent_repeat"] = True
            result["allow_many_static"] = True
            result["allow_low_light"] = True
        result["evidence"].append(sentence[:300])
    result["explicit"] = bool(result["evidence"])
    return result


def merge_user_policy(
    stored: dict[str, Any] | None,
    *,
    constraints: list[dict[str, Any]] | None,
    prohibitions: list[dict[str, Any]] | None,
    overrides: dict[str, Any] | None,
) -> dict[str, Any]:
    """Слить сохранённые требования/разрешения проекта с текущим сообщением.

    Ранее выданные требования и разрешения сохраняются, пока пользователь сам
    не изменит требование или не скажет «не разрешаю...».
    """
    stored = stored if isinstance(stored, dict) else {}
    merged_constraints: dict[str, dict[str, Any]] = {
        str(c.get("shot_id")): dict(c)
        for c in (stored.get("constraints") or [])
        if isinstance(c, dict) and c.get("shot_id")
    }
    merged_prohibitions: dict[str, dict[str, Any]] = {
        str(p.get("shot_id")): dict(p)
        for p in (stored.get("prohibitions") or [])
        if isinstance(p, dict) and p.get("shot_id")
    }
    stored_overrides = stored.get("overrides") if isinstance(stored.get("overrides"), dict) else {}
    merged_overrides: dict[str, Any] = {
        "explicit": bool(stored_overrides.get("explicit")),
        "allow_weak_motion": bool(stored_overrides.get("allow_weak_motion")),
        "allow_adjacent_repeat": bool(stored_overrides.get("allow_adjacent_repeat")),
        "allow_many_static": bool(stored_overrides.get("allow_many_static")),
        "allow_low_light": bool(stored_overrides.get("allow_low_light")),
        "evidence": list(stored_overrides.get("evidence") or []),
        "denials": list(stored_overrides.get("denials") or []),
    }

    def _families_for_motion(motion: str) -> set[str]:
        if motion in ("dolly_in", "dolly_out", "dolly"):
            return {"dolly_in", "dolly_out", "dolly"}
        if motion in ("arc_cw", "arc_ccw", "arc"):
            return {"arc", "arc_cw", "arc_ccw"}
        return {motion}

    for new_c in constraints or []:
        sid = str(new_c.get("shot_id") or "")
        if not sid:
            continue
        req = str(new_c.get("required_motion") or "")
        # новое явное требование вытесняет прежнее для этого плана
        merged_constraints[sid] = dict(new_c)
        # и снимает запрет того же семейства движения
        existing_p = merged_prohibitions.get(sid)
        if existing_p:
            fam = _families_for_motion(req)
            left = [m for m in existing_p.get("forbidden_motions") or [] if m not in fam]
            if left:
                existing_p["forbidden_motions"] = left
                existing_p["forbidden_motion"] = left[0]
            else:
                merged_prohibitions.pop(sid, None)

    for new_p in prohibitions or []:
        sid = str(new_p.get("shot_id") or "")
        if not sid:
            continue
        fam = _families_for_motion(str(new_p.get("forbidden_motion") or ""))
        if sid in merged_constraints and str(merged_constraints[sid].get("required_motion") or "") in fam:
            merged_constraints.pop(sid, None)
        existing_p = merged_prohibitions.get(sid)
        if existing_p:
            existing_p["forbidden_motions"] = sorted(set(existing_p.get("forbidden_motions") or []) | fam)
            existing_p["forbidden_motion"] = (new_p.get("forbidden_motion") or existing_p["forbidden_motions"][0])
            existing_p["evidence"] = new_p.get("evidence") or existing_p.get("evidence")
        else:
            merged_prohibitions[sid] = {
                **new_p,
                "forbidden_motions": sorted(set(new_p.get("forbidden_motions") or fam)),
            }

    if isinstance(overrides, dict):
        for flag in ("allow_weak_motion", "allow_adjacent_repeat", "allow_many_static", "allow_low_light"):
            if overrides.get(flag):
                merged_overrides[flag] = True
        if overrides.get("explicit"):
            merged_overrides["explicit"] = True
        for deny_flag, allow_flag in (
            ("deny_weak_motion", "allow_weak_motion"),
            ("deny_adjacent_repeat", "allow_adjacent_repeat"),
            ("deny_many_static", "allow_many_static"),
            ("deny_low_light", "allow_low_light"),
        ):
            if overrides.get(deny_flag):
                merged_overrides[allow_flag] = False
                merged_overrides["explicit"] = False
        for item in overrides.get("evidence") or []:
            if item not in merged_overrides["evidence"]:
                merged_overrides["evidence"].append(item)
        for item in overrides.get("denials") or []:
            if item not in merged_overrides["denials"]:
                merged_overrides["denials"].append(item)
        merged_overrides["explicit"] = bool(
            merged_overrides.get("allow_weak_motion")
            or merged_overrides.get("allow_adjacent_repeat")
            or merged_overrides.get("allow_many_static")
            or merged_overrides.get("allow_low_light")
        )
    return {
        "constraints": list(merged_constraints.values()),
        "prohibitions": list(merged_prohibitions.values()),
        "overrides": merged_overrides,
    }


def motion_matches_constraint(motion_key: str, required_motion: str) -> bool:
    if required_motion == "static":
        return motion_key == "static"
    if required_motion == "arc":
        return motion_key.startswith("arc")
    if required_motion == "dolly":
        return motion_key.startswith("dolly")
    return motion_key == required_motion


def motion_constraint_errors(
    shots: list[dict[str, Any]],
    constraints: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Отказ, если LLM подменил явно заданный пользователем тип движения."""
    if not constraints:
        return []
    by_id = {str(s.get("shot_id") or ""): (i, s) for i, s in enumerate(shots)}
    errors: list[dict[str, Any]] = []
    labels = {
        "dolly_in": "приближение",
        "dolly_out": "отдаление",
        "dolly": "dolly (приближение/отдаление)",
        "arc": "облёт по дуге",
        "static": "статичная камера",
    }
    for constraint in constraints:
        sid = str(constraint.get("shot_id") or "")
        if sid not in by_id:
            continue
        idx, shot = by_id[sid]
        actual = shot_motion_metrics(shot, idx)
        required = str(constraint.get("required_motion") or "")
        if motion_matches_constraint(str(actual.get("motion_key") or ""), required):
            continue
        errors.append({
            "code": "USER_MOTION_CONSTRAINT_VIOLATION",
            "shot_id": sid,
            "shot_index": idx,
            "required_motion": required,
            "required_motion_label": labels.get(required, required),
            "actual_motion": actual.get("motion_key"),
            "actual_motion_label": actual.get("motion_label"),
            "user_constraint": constraint,
            "options": constraint_options(constraint),
            "message": (
                f"План {idx + 1} ({sid}): пользователь явно задал «{labels.get(required, required)}», "
                f"а выбрано «{actual.get('motion_label')}». Не подменяй тип движения ради гейта — "
                "верни запрошенное движение или объясни конфликт и предложи варианты."
            ),
        })
    return errors


def motion_prohibition_errors(
    shots: list[dict[str, Any]],
    prohibitions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Отказ, если выбран тип движения, явно запрещённый пользователем («не делай облёт»)."""
    if not prohibitions:
        return []
    by_id = {str(s.get("shot_id") or ""): (i, s) for i, s in enumerate(shots)}
    errors: list[dict[str, Any]] = []
    for prohibition in prohibitions:
        sid = str(prohibition.get("shot_id") or "")
        if sid not in by_id:
            continue
        idx, shot = by_id[sid]
        actual = shot_motion_metrics(shot, idx)
        actual_key = str(actual.get("motion_key") or "")
        forbidden = prohibition.get("forbidden_motions") or [prohibition.get("forbidden_motion")]
        if not any(
            motion_matches_constraint(actual_key, str(item))
            for item in forbidden if item
        ):
            continue
        errors.append({
            "code": "USER_MOTION_CONSTRAINT_VIOLATION",
            "constraint_kind": "prohibition",
            "shot_id": sid,
            "shot_index": idx,
            "forbidden_motion": forbidden[0] if forbidden else None,
            "forbidden_motions": list(forbidden),
            "actual_motion": actual_key,
            "actual_motion_label": actual.get("motion_label"),
            "user_constraint": prohibition,
            "options": [
                f"выбрать для плана {idx + 1} ({sid}) движение, не запрещённое пользователем",
                "уточнить у пользователя, если запрет нужно снять",
            ],
            "message": (
                f"План {idx + 1} ({sid}): пользователь явно запретил "
                f"«{', '.join(str(x) for x in forbidden if x)}», а выбрано "
                f"«{actual.get('motion_label')}». Не подменяй требование пользователя — "
                "выбери другое движение или уточни запрет."
            ),
        })
    return errors


def constraint_options(constraint: dict[str, Any]) -> list[str]:
    idx = int(constraint.get("shot_index") or 0) + 1
    sid = constraint.get("shot_id")
    return [
        f"изменить соседний план (рядом с планом {idx} {sid}), чтобы движения не повторялись",
        "явно разрешить исключение пользователем: например «разрешаю исключение: два приближения подряд» "
        "или «разрешаю почти статичное движение ниже порога»",
        f"оставить явно запрошенное движение плана {idx} и объяснить, почему гейт его не пропускает",
    ]


def _num(value: Any, default: float | None = None) -> float | None:
    if isinstance(value, bool):
        return default
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(out):
        return default
    return out


def _motion_key(preset: str, start: dict[str, Any], end: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    r0 = _num(start.get("radius_u"))
    r1 = _num(end.get("radius_u"))
    az0 = _num(start.get("azimuth_deg"))
    az1 = _num(end.get("azimuth_deg"))
    if preset == "static":
        return "static", "камера неподвижна", {
            "distance_change": 0.0,
            "distance_change_relative": 0.0,
            "angle_change_deg": 0.0,
        }
    if preset == "dolly":
        if r0 is None or r1 is None:
            return "dolly", "приближение/отдаление", {
                "distance_change": None,
                "distance_change_relative": None,
                "angle_change_deg": 0.0,
            }
        delta = abs(r1 - r0)
        relative = delta / max(abs(r0), _EPS)
        if r1 < r0:
            return "dolly_in", "приближение", {
                "distance_change": delta,
                "distance_change_relative": relative,
                "angle_change_deg": 0.0,
            }
        if r1 > r0:
            return "dolly_out", "отдаление", {
                "distance_change": delta,
                "distance_change_relative": relative,
                "angle_change_deg": 0.0,
            }
        return "dolly", "приближение/отдаление без изменения", {
            "distance_change": 0.0,
            "distance_change_relative": 0.0,
            "angle_change_deg": 0.0,
        }
    if preset == "arc":
        if az0 is None or az1 is None:
            return "arc", "облёт по дуге", {
                "distance_change": 0.0,
                "distance_change_relative": 0.0,
                "angle_change_deg": None,
            }
        angle = abs(az1 - az0)
        if az1 > az0:
            return "arc_cw", f"облёт по дуге {angle:.0f}°", {
                "distance_change": 0.0,
                "distance_change_relative": 0.0,
                "angle_change_deg": angle,
            }
        if az1 < az0:
            return "arc_ccw", f"облёт по дуге {angle:.0f}°", {
                "distance_change": 0.0,
                "distance_change_relative": 0.0,
                "angle_change_deg": angle,
            }
        return "arc", "облёт без изменения угла", {
            "distance_change": 0.0,
            "distance_change_relative": 0.0,
            "angle_change_deg": 0.0,
        }
    return str(preset or "unknown"), str(preset or "неизвестное движение"), {
        "distance_change": None,
        "distance_change_relative": None,
        "angle_change_deg": None,
    }


def shot_motion_metrics(shot: dict[str, Any], index: int) -> dict[str, Any]:
    cam = shot.get("camera") or {}
    preset = str(cam.get("preset") or "")
    start = cam.get("start") or {}
    end = cam.get("end") or {}
    motion_key, motion_label, changes = _motion_key(preset, start, end)
    rel = changes.get("distance_change_relative")
    angle = changes.get("angle_change_deg")
    if preset == "static":
        strength = 0.0
    elif preset == "dolly":
        strength = (float(rel) / MIN_DOLLY_RELATIVE_CHANGE) if rel is not None else 0.0
    elif preset == "arc":
        strength = (float(angle) / MIN_ARC_CHANGE_DEG) if angle is not None else 0.0
    else:
        strength = 0.0
    lighting = shot.get("lighting") or {}
    key_intensity = _num(lighting.get("key_intensity"))
    return {
        "shot_id": str(shot.get("shot_id") or f"shot_{index + 1}"),
        "shot_index": index,
        "duration_ms": int(shot.get("duration_ms") or 0) if isinstance(shot.get("duration_ms"), int) else None,
        "preset": preset,
        "is_static": preset == "static",
        "motion_key": motion_key,
        "motion_label": motion_label,
        "motion_strength": round(float(strength), 6),
        "distance_change": changes.get("distance_change"),
        "distance_change_relative": rel,
        "angle_change_deg": angle,
        "key_intensity": key_intensity,
    }


def evaluate_storyboard_quality(
    shots: list[dict[str, Any]],
    *,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Жёсткие гейты плана до сборки/сохранения версии.

    `policy` — только явные разрешения пользователя, распарсенные кодом из
    AgentTask.query (`parse_gate_overrides`). LLM не может ослабить гейт.
    """
    policy = policy if isinstance(policy, dict) else {}
    allow_weak = bool(policy.get("allow_weak_motion"))
    allow_adjacent = bool(policy.get("allow_adjacent_repeat"))
    allow_many_static = bool(policy.get("allow_many_static"))
    allow_low_light = bool(policy.get("allow_low_light"))
    overrides: list[dict[str, Any]] = []

    def note_override(rule: str, *, shot_id: str | None = None, extra: dict[str, Any] | None = None) -> None:
        item: dict[str, Any] = {
            "rule": rule,
            "shot_id": shot_id,
            "source": "user_explicit_permission",
            "evidence": list(policy.get("evidence") or []),
        }
        if extra:
            item.update(extra)
        overrides.append(item)

    per_shot = [shot_motion_metrics(s, i) for i, s in enumerate(shots or []) if isinstance(s, dict)]
    errors: list[dict[str, Any]] = []

    for item in per_shot:
        sid = item["shot_id"]
        index = item["shot_index"]
        preset = item["preset"]
        if preset == "dolly":
            rel = item.get("distance_change_relative")
            if rel is None or float(rel) < MIN_DOLLY_RELATIVE_CHANGE - _EPS:
                if allow_weak:
                    note_override("motion_too_weak", shot_id=sid, extra={
                        "preset": preset,
                        "relative_change": rel,
                    })
                else:
                    actual = float(rel) if rel is not None else None
                    errors.append({
                        "code": "MOTION_TOO_WEAK",
                        "shot_id": sid,
                        "shot_index": index,
                        "change_kind": "distance",
                        "preset": preset,
                        "actual_relative_change": round(actual, 6) if actual is not None else None,
                        "required_relative_change": MIN_DOLLY_RELATIVE_CHANGE,
                        "message": (
                            f"План {index + 1} ({sid}): слишком слабое изменение дистанции "
                            f"({((actual or 0.0) * 100):.1f}% < {MIN_DOLLY_RELATIVE_CHANGE * 100:.0f}%) — "
                            "нужно приближение или отдаление не менее 20% радиуса."
                        ),
                    })
        elif preset == "arc":
            angle = item.get("angle_change_deg")
            if angle is None or float(angle) < MIN_ARC_CHANGE_DEG - _EPS:
                if allow_weak:
                    note_override("motion_too_weak", shot_id=sid, extra={
                        "preset": preset,
                        "angle_deg": angle,
                    })
                else:
                    actual_angle = float(angle) if angle is not None else None
                    errors.append({
                        "code": "MOTION_TOO_WEAK",
                        "shot_id": sid,
                        "shot_index": index,
                        "change_kind": "angle",
                        "preset": preset,
                        "actual_angle_deg": round(actual_angle, 3) if actual_angle is not None else None,
                        "required_angle_deg": MIN_ARC_CHANGE_DEG,
                        "message": (
                            f"План {index + 1} ({sid}): слишком слабое изменение угла "
                            f"({(actual_angle or 0.0):.1f}° < {MIN_ARC_CHANGE_DEG:.0f}°) — "
                            "нужен облёт не менее 20°."
                        ),
                    })
        key_intensity = item.get("key_intensity")
        if key_intensity is not None and float(key_intensity) < MIN_KEY_INTENSITY - _EPS:
            if allow_low_light:
                note_override("lighting_too_dark", shot_id=sid, extra={
                    "key_intensity": key_intensity,
                })
            else:
                errors.append({
                    "code": "LIGHTING_TOO_DARK",
                    "shot_id": sid,
                    "shot_index": index,
                    "actual_key_intensity": round(float(key_intensity), 4),
                    "required_key_intensity": MIN_KEY_INTENSITY,
                    "message": (
                        f"План {index + 1} ({sid}): ключевой свет слишком слабый "
                        f"({float(key_intensity):.2f} < {MIN_KEY_INTENSITY:.2f}) — "
                        "есть риск тёмного кадра."
                    ),
                })

    # Запрет одинакового движения в соседних планах.
    for left, right in zip(per_shot, per_shot[1:]):
        if left["motion_key"] == right["motion_key"]:
            if allow_adjacent:
                note_override("adjacent_motion_repeat", shot_id=right["shot_id"], extra={
                    "from_shot_id": left["shot_id"],
                    "to_shot_id": right["shot_id"],
                    "motion_key": left["motion_key"],
                })
            else:
                errors.append({
                    "code": "ADJACENT_MOTION_REPEAT",
                    "from_shot_id": left["shot_id"],
                    "to_shot_id": right["shot_id"],
                    "motion_key": left["motion_key"],
                    "motion_label": left["motion_label"],
                    "message": (
                        f"Соседние планы {left['shot_id']} и {right['shot_id']} используют "
                        f"одно и то же движение «{left['motion_label']}» — нужен другой приём."
                    ),
                })

    dynamic = [item for item in per_shot if not item["is_static"]]
    required_dynamic = max(2, len(per_shot) - 1) if per_shot else 0
    if per_shot and len(dynamic) < required_dynamic:
        if allow_many_static:
            note_override("insufficient_motion", extra={"static_count": len(per_shot) - len(dynamic)})
        else:
            errors.append({
                "code": "INSUFFICIENT_MOTION",
                "dynamic_count": len(dynamic),
                "required_dynamic_count": required_dynamic,
                "static_count": len(per_shot) - len(dynamic),
                "message": (
                    f"Движение должно быть минимум в {required_dynamic} из {len(per_shot)} планов "
                    f"(сейчас движется {len(dynamic)}); статичных планов слишком много."
                ),
            })

    strengths = [float(item["motion_strength"]) for item in per_shot]
    keys = [item["motion_key"] for item in per_shot]
    key_values = [float(item["key_intensity"]) for item in per_shot if item.get("key_intensity") is not None]
    dolly_rel = [
        float(item["distance_change_relative"])
        for item in per_shot
        if item["preset"] == "dolly" and item.get("distance_change_relative") is not None
    ]
    arc_angles = [
        float(item["angle_change_deg"])
        for item in per_shot
        if item["preset"] == "arc" and item.get("angle_change_deg") is not None
    ]
    adjacent_repeats = sum(
        1 for left, right in zip(keys, keys[1:]) if left == right
    )
    metrics = {
        "shots_count": len(per_shot),
        "dynamic_count": len(dynamic),
        "static_count": len(per_shot) - len(dynamic),
        "min_motion_strength": round(min(strengths), 6) if strengths else 0.0,
        "mean_motion_strength": round(sum(strengths) / len(strengths), 6) if strengths else 0.0,
        "motion_strengths": [round(v, 6) for v in strengths],
        "motion_keys": keys,
        "distinct_motion_count": len(set(keys)),
        "adjacent_repeat_count": adjacent_repeats,
        "min_key_intensity": round(min(key_values), 6) if key_values else None,
        "mean_key_intensity": round(sum(key_values) / len(key_values), 6) if key_values else None,
        "min_dolly_relative_change": round(min(dolly_rel), 6) if dolly_rel else None,
        "min_arc_change_deg": round(min(arc_angles), 6) if arc_angles else None,
    }
    return {
        "ok": not errors,
        "errors": errors,
        "metrics": metrics,
        "shots": per_shot,
        "overrides_applied": overrides,
        "policy": {
            "explicit": bool(policy.get("explicit")),
            "allow_weak_motion": allow_weak,
            "allow_adjacent_repeat": allow_adjacent,
            "allow_many_static": allow_many_static,
            "allow_low_light": allow_low_light,
            "evidence": list(policy.get("evidence") or []),
        },
        "thresholds": {
            "min_dolly_relative_change": MIN_DOLLY_RELATIVE_CHANGE,
            "min_arc_change_deg": MIN_ARC_CHANGE_DEG,
            "min_key_intensity": MIN_KEY_INTENSITY,
        },
    }


def compare_metrics(previous: dict[str, Any], candidate: dict[str, Any]) -> list[dict[str, Any]]:
    """Информационный список ухудшений метрик относительно предыдущей версии.

    P6.4: это НЕ блокирующий гейт. Блокируются только нарушения порогов
    (`evaluate_storyboard_quality`): явная просьба «спокойнее/темнее» может
    снизить метрики, если все пороги соблюдены. Результат используется для
    прозрачного сравнения версий в ответе/UI/логах.
    """
    regressions: list[dict[str, Any]] = []

    def must_not_decrease(name: str, label: str) -> None:
        p = previous.get(name)
        c = candidate.get(name)
        if p is None or c is None:
            return
        if float(c) < float(p) - 1e-6:
            regressions.append({
                "code": "VERSION_REGRESSION",
                "metric": name,
                "label": label,
                "previous": float(p),
                "candidate": float(c),
                "message": f"Новая версия хуже по метрике «{label}»: было {float(p):.3f}, стало {float(c):.3f}.",
            })

    def must_not_increase(name: str, label: str) -> None:
        p = previous.get(name)
        c = candidate.get(name)
        if p is None or c is None:
            return
        if float(c) > float(p) + 1e-6:
            regressions.append({
                "code": "VERSION_REGRESSION",
                "metric": name,
                "label": label,
                "previous": float(p),
                "candidate": float(c),
                "message": f"Новая версия хуже по метрике «{label}»: было {float(p):.3f}, стало {float(c):.3f}.",
            })

    must_not_decrease("min_motion_strength", "минимальная сила движения")
    must_not_decrease("mean_motion_strength", "средняя сила движения")
    must_not_decrease("min_key_intensity", "минимальная яркость ключевого света")
    must_not_decrease("mean_key_intensity", "средняя яркость ключевого света")
    must_not_decrease("distinct_motion_count", "число разных приёмов движения")
    must_not_increase("adjacent_repeat_count", "повторы движения в соседних планах")
    must_not_increase("static_count", "число статичных планов")
    return regressions


def metric_changes(previous: dict[str, Any], candidate: dict[str, Any]) -> list[dict[str, Any]]:
    """Полная дельта ключевых метрик для сравнения версий (без блокировки)."""
    keys = (
        "min_motion_strength",
        "mean_motion_strength",
        "distinct_motion_count",
        "adjacent_repeat_count",
        "static_count",
        "min_key_intensity",
        "mean_key_intensity",
    )
    out: list[dict[str, Any]] = []
    for key in keys:
        p = previous.get(key)
        c = candidate.get(key)
        if p is None or c is None:
            continue
        out.append({
            "metric": key,
            "previous": float(p),
            "candidate": float(c),
            "delta": round(float(c) - float(p), 6),
        })
    return out


def evaluate_qa_gate(report: dict[str, Any] | None) -> dict[str, Any]:
    """Жёсткий гейт по техническому QA-отчёту Cinema (яркость/целостность/замечания)."""
    if not isinstance(report, dict) or not report:
        return {
            "ok": None,
            "blocked": False,
            "available": False,
            "verdict": None,
            "errors": [],
            "metrics": {},
            "note": "Гейт качества: техническая проверка пока недоступна",
        }
    thresholds = report.get("thresholds") or {}
    allowed_mean_luma_min = _num(thresholds.get("mean_luma_min"), DEFAULT_QA_MEAN_LUMA_MIN)
    if allowed_mean_luma_min is None:
        allowed_mean_luma_min = DEFAULT_QA_MEAN_LUMA_MIN
    exposure = report.get("exposure") or {}
    aggregate = exposure.get("aggregate") or {}
    integrity = report.get("integrity") or {}
    verdict = report.get("verdict")
    findings = [
        f for f in (report.get("findings") or [])
        if isinstance(f, dict) and not f.get("resolved")
    ]
    exposure_frames = [
        f for f in (exposure.get("frames") or [])
        if isinstance(f, dict)
    ]

    dark_frames: set[int] = set()
    for finding in findings:
        if finding.get("defect") == "underexposed" and finding.get("frame") is not None:
            try:
                dark_frames.add(int(finding["frame"]))
            except (TypeError, ValueError):
                pass
    for frame in exposure_frames:
        metrics = frame.get("metrics") or {}
        mean_luma = _num(metrics.get("mean_luma"))
        frame_no = frame.get("frame")
        if frame_no is None:
            continue
        status = str(frame.get("status") or "ok")
        if status != "ok" or (mean_luma is not None and mean_luma < allowed_mean_luma_min - _EPS):
            try:
                dark_frames.add(int(frame_no))
            except (TypeError, ValueError):
                pass

    mean_luma_min = _num(aggregate.get("mean_luma_min"))
    if mean_luma_min is None:
        frame_values = [
            _num((frame.get("metrics") or {}).get("mean_luma"))
            for frame in exposure_frames
        ]
        frame_values = [v for v in frame_values if v is not None]
        if frame_values:
            mean_luma_min = min(frame_values)
    exposure_ok = exposure.get("ok")
    integrity_ok = integrity.get("ok")

    major = [f for f in findings if str(f.get("severity")) == "major"]
    critical = [f for f in findings if str(f.get("severity")) == "critical"]
    errors: list[dict[str, Any]] = []
    if integrity_ok is False:
        errors.append({
            "code": "QA_INTEGRITY_FAILED",
            "message": "Техническая проверка выявила нарушение целостности ролика — черновик не принят.",
            "details": {"integrity": integrity},
        })
    dark_evidence = (
        exposure_ok is False
        or bool(dark_frames)
        or (mean_luma_min is not None and mean_luma_min < allowed_mean_luma_min - _EPS)
    )
    if dark_evidence:
        errors.append({
            "code": "QA_TOO_DARK",
            "message": (
                "Порог яркости не пройден: "
                f"минимальная средняя яркость {mean_luma_min if mean_luma_min is not None else '—'}"
                f" (нужно >= {allowed_mean_luma_min:.1f})"
                + (f"; тёмные кадры: {', '.join(str(x) for x in sorted(dark_frames))}" if dark_frames else "")
            ),
            "details": {
                "mean_luma_min": mean_luma_min,
                "required_mean_luma_min": allowed_mean_luma_min,
                "dark_frames": sorted(dark_frames),
                "exposure_ok": exposure_ok,
            },
        })
    other_major = [
        f for f in findings
        if str(f.get("severity")) in ("major", "critical")
        and not (f.get("defect") == "underexposed")
    ]
    if other_major:
        errors.append({
            "code": "QA_FINDINGS_MAJOR",
            "message": "Техническая проверка нашла существенные дефекты, кроме яркости — черновик не принят.",
            "details": {
                "findings": other_major[:8],
                "major_count": len(major),
                "critical_count": len(critical),
            },
        })
    if verdict in ("fail", "needs_fix") and not errors:
        errors.append({
            "code": "QA_VERDICT_NOT_PASS",
            "message": f"Техническая проверка вернула вердикт {verdict} — черновик не принят.",
            "details": {"verdict": verdict},
        })

    blocked = bool(errors)
    if blocked:
        if any(e["code"] == "QA_TOO_DARK" for e in errors):
            note = "Гейт качества: черновик не принят — тёмный кадр"
        else:
            note = "Гейт качества: черновик не принят — есть технические блокеры"
    elif verdict == "pass":
        note = "Гейт качества: пройден (техническая проверка: pass)"
    else:
        note = (
            "Гейт качества: технических блокеров нет"
            f" (техническая проверка: {verdict or '—'}; художественная оценка — за пользователем)"
        )
    return {
        "ok": not blocked,
        "blocked": blocked,
        "available": True,
        "verdict": verdict,
        "errors": errors,
        "metrics": {
            "integrity_ok": integrity_ok,
            "exposure_ok": exposure_ok,
            "mean_luma_min": mean_luma_min,
            "mean_luma_median": _num(aggregate.get("mean_luma_median")),
            "mean_luma_max": _num(aggregate.get("mean_luma_max")),
            "required_mean_luma_min": allowed_mean_luma_min,
            "dark_frames": sorted(dark_frames),
            "major_count": len(major),
            "critical_count": len(critical),
            "verdict": verdict,
        },
        "thresholds": {
            "mean_luma_min": allowed_mean_luma_min,
        },
        "note": note,
    }
