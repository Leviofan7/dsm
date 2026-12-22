# P6.4-QG — жёсткие гейты качества и сравнение версий

## Что сделано

1. **Детерминированные гейты кодом (без LLM)** — `backend/services/storyboard_quality.py`:
   - `MIN_DOLLY_RELATIVE_CHANGE = 0.20` — dolly обязан менять радиус не менее чем на 20%
     относительно старта (контрактный минимум 0.25 u сохранён, но 0.25/10 = 2.5% теперь не проходит);
   - `MIN_ARC_CHANGE_DEG = 20.0` — arc не меньше 20°;
   - `MIN_KEY_INTENSITY = 0.5` — слишком слабый ключевой свет отсекается до рендера;
   - одинаковое движение в соседних планах запрещено
     (`dolly_in`/`dolly_out`/`arc_cw`/`arc_ccw`/`static` → `ADJACENT_MOTION_REPEAT`);
   - не более одного статичного плана (`INSUFFICIENT_MOTION`, минимум `max(2, N-1)` движущихся планов);
   - ошибки возвращаются структурированно (`MOTION_TOO_WEAK`, `ADJACENT_MOTION_REPEAT`,
     `LIGHTING_TOO_DARK`, `INSUFFICIENT_MOTION`) с `details.quality_gate`, `details.errors`, `details.metrics`.

2. **Автоматический возврат на переделку**:
   - каждый отказ гейта пишется в `cinema_storyboard_quality_checks`
     (`project_id`, `task_id`, `action`, `round`, `status`, `errors_json`, `metrics_json`);
   - максимум `MAX_REWORK_ROUNDS = 3` круга на `(project, task, action)`;
   - отказ `retryable=True` до 3-го круга; на 3-м — `retryable=False`, `rework_exhausted=True`,
     в сообщении «круги автоматической переделки исчерпаны»;
   - `LLMManager._quality_gate_retry_nudge` детерминированно добавляет системе инструкцию
     «вернись на переделку и исправь ошибки» (с списком ошибок и остатком кругов),
     а после исчерпания — «остановись, покажи ошибки, не публикуй и не запускай рендер».

3. **Сравнение версий** (`revise_shot`) — правило `thresholds_only`:
   - блокируются только нарушения жёстких порогов (`MOTION_TOO_WEAK`, `ADJACENT_MOTION_REPEAT`,
     `LIGHTING_TOO_DARK`, `INSUFFICIENT_MOTION`);
   - снижение `min/mean_motion_strength` или `min/mean_key_intensity` само по себе
     не является `VERSION_REGRESSION`: явные просьбы «спокойнее/темнее» выполняются,
     если все пороги соблюдены;
   - метрики всё равно сравниваются и возвращаются для прозрачности:
     `quality_gate.metrics`, `previous_metrics`, `metric_changes`, `metric_regressions`
     (информационно), `version_rule: "thresholds_only"`;
   - при нарушении порога транзакция не создаёт новую revision — текущей остаётся старая.

3.1. **Явные требования пользователя и разрешения (после e2e-разбора)**:
   - `parse_motion_constraints` читает **только** реальный `AgentTask.query` (не `reason` LLM):
     «план 2 — приближение / отдаление / облёт / static», включая «почти статичное»;
   - если patch подменяет явно заданный тип движения (например, просили приближение, а
     режиссёр поставил `arc 20°` ради зелёных метрик) — отказ
     `USER_MOTION_CONSTRAINT_VIOLATION`;
   - если явное требование конфликтует с правилом гейта (`ADJACENT_MOTION_REPEAT`,
     `MOTION_TOO_WEAK`, `INSUFFICIENT_MOTION`) — ошибка получает
     `requires_user_decision=true`, `retryable=false`, `options` (изменить соседний план /
     явно разрешить исключение) и `quality_gate_retry` больше не подменяет движение;
   - `parse_gate_overrides` читает явное разрешение пользователя из `AgentTask.query`
     («разрешаю исключение: два приближения подряд», «разрешаю почти статичное движение
     ниже порога», «разрешаю два статичных плана подряд») и кодом снимает конкретное
     правило (`allow_adjacent_repeat`, `allow_weak_motion`, `allow_many_static`,
     `allow_low_light`); применённые исключения возвращаются в `overrides_applied`;
   - e2e-сценарий закреплён тестами `test_explicit_motion_not_substituted_and_user_permission_lifts_gate`
     и `test_explicit_static_conflict_and_permission`.

4. **Порог яркости после рендера (QA-гейт)**:
   - `evaluate_qa_gate(report)` проверяет `integrity.ok`, `exposure.ok`,
     `mean_luma_min >= thresholds.mean_luma_min` (18.0), тёмные кадры, major/critical findings;
   - тёмный/битый черновик получает `preview.ready = false`, `quality_gate.blocked = true`,
     `quality_note` и `qa.quality_gate`;
   - proactive final-предложение не создаётся, активное снимается (`superseded`);
   - `approve_final_revision` и `enqueue_render(profile="final")` возвращают `QA_GATE_BLOCKED`,
     если кэшированный QA-гейт черновика заблокирован;
   - старые кэши preview с `dark_frames` без `quality_gate` поддерживаются fallback-гейтом.

5. **UI** (`components/chat/storyboard-workspace.tsx`):
   - при `quality_gate.blocked` видео/кадры черновика скрываются, показывается красный блок
     «Черновик не принят гейтом качества» со списком ошибок и кнопкой «Исправить черновик»;
   - для прошедшего гейт черновика сохраняется плеер, контрольные кадры, QA-note и final-предложение.

6. **Capabilities**:
   - `capabilities().quality.hard_gates` содержит все пороги, версию-сравнение и
     `max_rework_rounds: 3` (при сохранении `max_auto_corrections_per_cycle: 2` для совместимости);
   - `camera.presets.dolly` явно указывает относительный порог 20%.

## Проверка

- `tests/test_storyboard_quality_gates.py` — 11 тестов: слабый dolly, лимит 3 круга,
  соседний повтор, слабый свет, слишком много статики, static-замена после static,
  явное «спокойнее/темнее» в пределах порогов, отказ при нарушении порога,
  **явные ограничения типа движения/static и разрешение пользователя**, тёмный/чистый QA,
  детерминированный nudge в LLM-цикле.
- **Живой end-to-end** (беседа `2bc07eee-39fe-4b3a-9323-e9704f3548b0`):
  - проект `sbp_eb152becef97`, создание rev1 — гейт пройден (4 плана: `dolly_in 35%`,
    `arc 96°`, `dolly_out 60%`, один `static`);
  - запрос «план 2 спокойнее и темнее»: вызов `revise_shot` с `dolly_in 5.2→4.16` (20%)
    отклонён `ADJACENT_MOTION_REPEAT` (план 1 уже `dolly_in`), режиссёр получил
    `quality_gate_retry` (круг 1/3) и переделал на `arc 20°` + light 0.9;
    revision 2 принята: `mean_motion_strength 2.385→1.435`, `mean_key_intensity 1.1375→1.075`,
    `adjacent_repeat_count=0`, `min_arc=20°`, `min_key=0.8` — без `VERSION_REGRESSION`;
  - «Одобряю версию 2» → approved; draft `job_adf829406352` succeeded (90 кадров, 6 fps);
  - QA-гейт: `ok=true`, `exposure.ok=true`, `mean_luma_min=33.28` (порог 18),
    `dark_frames=[]`, `major_count=0`, `critical_count=0`;
  - evidence: `p6-evidence/p64-e2e/ROUNDS.md`, `05-state.json`, `06-rounds.json`,
    `contact-sheet.jpg`, `draft.mp4`, `frames/`, SSE-логи `01`–`04`.
- **Существующие storyboard-тесты** обновлены там, где фикстуры намеренно ухудшали
  камеру: static после arc заменён на более сильный arc (100°), т.к. adjacent static/слабый
  облёт теперь запрещены гейтом. Проверки длительностей/согласований/неизменности других
  планов не удалялись; для static-замены добавлен отдельный тест отказа. UX-тест усилен:
  тёмный черновик больше не создаёт final-предложение, чистый — создаёт.
  Примечание: старые storyboard-тесты untracked в git (`??`), поэтому `git diff` по ним пуст;
  изменения перечислены выше и видны в текущем содержимом файлов.
- **Полный pytest**: `425 passed, 7 failed` за **24.15 c** (без таймаута 180 c; общий вызов 26 c).
  Все 7 падений — `test_codex_mcp.py` и `test_codex_subscription.py`; в них
  `IntegrityError: FOREIGN KEY constraint failed` / 422 на codex-маршрутах.
  Доказательство, что это не P6.4:
  - на чистом HEAD `4c718d2` codex-тесты дают `24 passed`;
  - на **копии текущего дерева с удалёнными изменениями P6.4** (без `storyboard_quality.py`,
    без таблицы `CinemaStoryboardQualityCheck`, без P6.4-интеграций в storyboard/LLM) те же
    codex-тесты дают **те же 7 падений / 23 passed** (`pytest-copy-without-p64-codex.txt`);
  - в рабочем дереве codex-файлы уже имели локальные правки до P6.4 (+414/−60 в
    `codex.py`, `codex_subscription.py`, codex-route, `test_codex_subscription.py`).
  Вывод: `p6-evidence/p64-e2e/pytest-full.txt`, `pytest-head-codex.txt`,
  `pytest-copy-without-p64-codex.txt`.
- **Коммиты** (codex-правки оставлены unstaged):
  - `67e0616` `feat(storyboard): P6.1-P6.4 storyboard cycle, UX and quality gates`
  - `233fb40` `test(storyboard): commit storyboard cycle and P6.4 quality gate tests`
- `test_roles_yaml_keeps_canonical_permissions_after_edit` проходит после правки промпта;
  в `cinema_cinematographer.yaml` пример теперь `dolly` (3.2→2.5 u, 21.9%), `static` из
  примера убран.
- `npx tsc --noEmit`: изменённые UI-файлы без ошибок (остались только прежние
  несвязанные ошибки в `.next`, `file-tree.tsx`, `sources-dashboard.tsx`).
- Живое состояние старого проекта `sbp_9e55320407d7` (rev2, тёмные кадры 64/77/90):
  `current_preview.ready=false`, `quality_gate.blocked=true`, активное final-предложение снято.

## Что осталось (следующие пункты пользователя)

- Разделение ролей: режиссёр предлагает 3 варианта, отдельный критик выбирает по контрольным кадрам.
- Распределение моделей: сильная на режиссёра/критика, дешёвая/код на тайминги, проверки, рендер.
- Автоматический rework после QA-гейта рендера (сейчас QA-гейт блокирует выдачу и final,
  а переделка плана идёт через чат/кнопку «Исправить черновик»).
