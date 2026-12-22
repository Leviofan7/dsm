# P6.2 (DSM) — управляемые планы `orbit_storyboard`

**Статус:** P6.2 исправлен по `REVIEW-P6.2.md` (три дефекта P1/P1/P2),
**остановлен для повторного технического ревью P6.2**. P6.3 не начинался. `final` не запускался.
**Полный отчёт:** `/home/ai-line/Projects/cinema-mcp/REPORT-P6.2.md`.

## Что добавлено

- **Cinema:** шаблон `orbit_storyboard` + скрипт сцены
  `cinema/scenes/orbit_storyboard.py` вне `seed/`; доверенный реестр
  `config.template_script_path`; типизированный `SceneSpec.storyboard` (без
  `distance/sun`); камера `static/dolly/arc`, свет, плёночные склейки, маркеры
  `shot_id`, `views.json` с frame_map/cuts/контрольными позами; `control`
  (≤9 кадров без MP4), `benchmark`, `draft`, `preview`, `final`; целостность
  revision/manifest/resume/encode включает `storyboard_hash`, скрипт, JSON
  шаблона и ассеты.
- **Звук:** `orbit_ambient_v1`, акценты по фактическим границам планов
  (4.0/9.0 с на рев1/rev2), seed/fade из контракта; AAC stereo 48 кГц проверен.
- **QA:** `expected_cuts` и `expected_cut_hits` отличаются от неожиданных
  `possible_cut_or_jump`; контрольные кадры ≤9.
- **DSM:** таблица `cinema_storyboard_render_jobs`; мост
  `services/storyboard_render.py` в существующую очередь Cinema;
  `cinema_storyboard_enqueue_render` (`control/draft/preview`, `final` →
  `FINAL_REQUIRES_SEPARATE_APPROVAL`, идемпотентность по request_id);
  `cinema_storyboard_get` отдаёт `render_jobs`; новый инструмент
  `cinema_storyboard_publish_preview` публикует ≤9 уменьшенных контрольных кадров
  (+ лист/видео) в артефакты DSM. Исправлен `revise_shot` для правки только
  камеры/света без изменения длительности; разрешены переходы `rendering/review →
  awaiting_approval`; после успешного draft проект переходит в `review`
  (`get_project` вычисляет `render_jobs` до сериализации проекта, поэтому статус
  `review` возвращается сразу).

## Реальная проверка (синтетический approved storyboard, не рабочий проект пользователя)

- DSM project `sbp_d483c3d6dfff`, Cinema project `prj_06fa01c9552d`;
  рабочий проект `sbp_2a08ae3fec2b` (rev2 awaiting_approval) не изменялся.
- Rev1 hash `cc6e648f...`: control `job_ba7fb93251b3` (9/9), draft
  `job_1ddc06133819` (90/90, MP4/AAC); опубликованы 9 контрольных кадров + лист
  (+ видео для draft).
- Rev2 hash `4d5eaba6...` (правка только камеры `reveal_purpose`):
  control `job_7479289fc977` (9/9), draft `job_70932f5d09ec` (90/90); Cinema
  revision 2 в том же `prj_06fa01c9552d`.
- Движение камеры (средняя разница кадров): rev1 shot2 arc 25 vs 54 = **81.79**,
  rev2 static 25 vs 54 = **0.0**; static shot1 = 0 в обоих; dolly shot3 = 13.40.
  `views.json` фиксирует arc start/end и static start=end.
- QA: `expected_cuts=[25,55]`, оба `(24→25)` и `(54→55)` в `expected_cut_hits`;
  integrity ok, verdict `manual_review_required` (художественная приёмка не
  выполнялась). Звук: `accents_s=[4.0,9.0]`, AAC stereo 48 кГц, 15.0 с.
- Доказательства: `/home/ai-line/Projects/dsm/p6-evidence/p62-real-flow.json`,
  `p62-verification.json`, `p62-rev1/2-*.jpg/json`, `dsm-p62-tests.txt/.xml`,
  `p62-summary.json`.

## Тесты после исправлений REVIEW-P6.2

- Cinema `tests/test_p6_2_storyboard.py` — **13 passed** (9 исходных +
  4 регрессии); реальный Blender control — **1 passed**.
- Cinema полный набор — **65 passed, rc=0** (229.24 с)
  (`p6-evidence/cinema-p62-review-tests.txt`).
- DSM целевой набор 10 файлов — **151 passed, rc=0**
  (`p6-evidence/dsm-p62-review-tests.txt/.xml`; `test_storyboard_p6_2.py` — 10).
- Предыдущие доказательства (146 passed / 61 passed) сохранены в
  `dsm-p62-tests.txt/.xml` и `cinema-p62-tests.txt`.
- Полный DSM после P6.2 не перезапускался; 7 прежних падений codex-тестов не
  классифицируются как доказанно существовавшие до P6.1 (baseline не сохранён).

## Ограничения

- `final` в P6.2 не запускается автоматически; отдельное согласование — P6.3.
- Каждая новая revision делает полный повторный рендер draft; оптимизации по
  изменённым кадрам нет.
- QA техническая, не художественная; быстрый `arc` может давать minor
  `possible_cut_or_jump` внутри движения (не склейка).
- Платный чат не использовался; P6.3 не начат.

## Исправления по REVIEW-P6.2

- **P1 · helper камеры в версии рендера:** `cinema/storyboard_math.py` включён
  в явный реестр зависимостей и `template_hash` storyboard (`v2`), в
  `SceneSpec`/`scene_dict`/manifest (`template_dependencies_sha256`), в проверки
  revision/manifest/resume/encode; старый `orbit` hash не изменился. Изменение
  helper — `CONFLICT`; отсутствие helper — отказ до кадров; legacy manifest
  storyboard без отпечатка зависимостей явно отклоняется, без тихого upgrade.
- **P2 · повтор/preview после готового draft:** `enqueue_render` разрешён для
  текущей согласованной revision в `approved/rendering/review`; повтор
  request_id идемпотентен и возвращает прежний `job_id`; preview ставится
  новой задачей с переходом `review → rendering`; запреты final/устаревшей
  revision/cancelled сохранены.
- **P1 · production-state по текущей revision:** переход `rendering → review`
  учитывает только задания текущей revision и её `storyboard_hash`; активные
  `queued/running` удерживают `rendering`; старая succeeded, control без
  draft/preview и failed не завершают ожидание; `get_project(revision=старой)`
  не меняет статус текущей производства.
- **Регрессии DSM:** `test_p62_review_allows_idempotent_repeat_and_preview`,
  параметризованный `test_p62_current_revision_state_ignores_old_succeeded`
  (`queued/running/failed`), `test_p62_control_succeeded_alone_does_not_finish_review`;
  запрет cancelled в `test_p62_cancel_project_cancels_active_render_job`.
- **Доказательства:** `p6-evidence/dsm-p62-review-tests.txt/.xml`,
  `cinema-p62-review-tests.txt`, `p62-review-summary.json`.

**Следующий шаг:** остановиться на повторном ревью P6.2; **P6.3 не начинать** до принятия.
