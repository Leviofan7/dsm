# P6.3 (DSM) — сквозной творческий цикл через реальный чат

**Статус:** P6.3 реализован, реальный цикл пройден до **второго черновика**;
**остановлен для ревью**. `final` не запускался и не запрашивался. P6.2 принят
(`REVIEW-P6.2.md`), P6.1 принят ранее. Полный отчёт:
`/home/ai-line/Projects/cinema-mcp/REPORT-P6.3.md`. UX-дополнение:
`REPORT-P6.3-UX.md`.

## Что изменено в DSM

- `backend/models.py`: таблица `CinemaStoryboardFinalApproval`
  (`cinema_storyboard_final_approvals`) — отдельное final-разрешение на
  `(project_id, revision)`, `storyboard_hash`, `draft_job_id`, `status`,
  `decided_by`, `decision_text`, `task_id`.
- `backend/services/storyboard.py`:
  - `FINAL_APPROVAL_FORMAT_HINT` и строгий разбор команды final-разрешения;
  - `approve_final_revision(...)`: проверяет реальный `AgentTask` пользователя,
    текущую revision/hash, показанный успешный draft этой revision; обычное
    «Одобряю версию N», цитаты/вопросы/условия/отрицания отклоняются; повтор
    идемпотентен; ошибки `FINAL_REQUIRES_DRAFT_REVIEW`, `FINAL_REQUIRES_DRAFT`,
    `USER_FINAL_APPROVAL_REQUIRED`, `STALE_REVISION`, `FINAL_PROJECT_MISMATCH`;
  - `enqueue_render(profile="final")` требует approved final-разрешение именно
    этой revision/hash + `draft_job_id`, иначе `FINAL_REQUIRES_SEPARATE_APPROVAL`;
    request_id получает суффикс `:final:p63`; успешный final → `completed`;
  - capabilities P6.3: final available, requires separate approval + successful
    draft, формат/инструмент, `quality.max_auto_corrections_per_cycle=2`;
  - `get_project` возвращает `final_approval`; new revision не наследует final.
- `backend/mcp_servers/cinema_storyboard.py`: новый инструмент
  `cinema_storyboard_approve_final` (всего 11 storyboard-инструментов).
- `backend/roles/cinema_creative_director.yaml`: 12 инструментов, промпт P6.3
  (полный цикл, final только по отдельной явной команде, один get после enqueue).
- `backend/roles/doorman.yaml`: P6.3-маршрутизация; творческие заказы/`sbp_*`/
  раскадровка/черновики/согласования → `cinema_creative_director`, прямой P5
  `job_*`/`prj_*` без storyboard-контекста → `cinema_director`; guardrail
  «НЕ `coder`» восстановлен.
- Тесты: новый `backend/tests/test_storyboard_p6_3.py` (3), обновлены
  `test_storyboard_p6_1.py` и `test_storyboard_p6_2.py`.
- Исполняемый код Cinema не изменялся.

## Реальный чат: ключевые результаты

Проект `sbp_9e55320407d7`, беседа `138daa96-4d95-46b7-a19e-d318f45f3d06`
«P6.3 полный творческий цикл».

| Шаг | Task ID | Результат |
|---|---|---|
| Заказ → специалисты → rev1 | `1cd39ba6-52f9-4e52-9c14-2eb272eb163f` | rev1 hash `2c22c469…`; 3 плана 4000/5500/5500; сумма 15000; `awaiting_approval` |
| Реальное согласие rev1 (UI пользователя: `ОДОБРЯЮ ВЕРСИЮ 1`) | `8f9e3e49-f449-424b-8f6e-e0218a827730` | approval rev1 `approved`, `decided_by=user`; авто draft `job_cb8e837ffbda` |
| Draft rev1 + показ черновика через раскадровку | job `job_cb8e837ffbda`; task `266d3832-2eef-4d74-a354-8aaa7e5b08c7` | 90/90 кадров, MP4+AAC; 6 кадров + лист + видео; проект `review` |
| Адресная правка (2-й план спокойнее/длиннее) | `810c4870-2560-4f33-9a67-2e5c7bc334e7` | rev2 hash `50caad0d…`; detail 4000→3500, purpose 5500→7000 (arc→dolly, key 1.10→0.90), earth 5500→4500; сумма 15000; `awaiting_approval` |
| Реальное согласие rev2 (UI пользователя: `Одобряю версию 2 проекта sbp_9e55320407d7`) | `78779ef6-1458-4f2b-8051-fee19979a171` | approval `efb0fa79…` `approved`, `decided_by=user`; авто draft `job_089af16c15ca`; проект `rendering` |
| Draft rev2 + показ черновика через раскадровку | job `job_089af16c15ca`; task `7fcae5fa-f042-496c-86f6-e95cca6ee177` | 90/90 кадров, MP4+AAC; 9 кадров + лист + видео; проект `review` |
| Final | — | **не запускался**: `final_approvals=[]`, `final_approval=null`, final jobs нет |

Подтверждение фактического изменения второго плана: в `views.json` rev1
`purpose_reveal` — `arc` radius 6.4u, az −30°→+40°; в rev2 — `dolly` radius
6.8→6.2u, az −30° фиксирован. В аудио акценты сместились с `[4.0, 9.5]` на
`[3.5, 10.5]` с.

## Техническое качество (не художественная оценка)

- Draft rev1: integrity ok (90/90, decode ok), H.264 640×360 6 fps 15.0 с,
  2 626 997 байт, AAC stereo 48 кГц; expected cuts `24→25`, `57→58` найдены;
  unexpected jumps кадры 36–44 (minor); `underexposed` major кадры 58, 74, 90;
  QA verdict `needs_fix`; `suggested_corrections=0`.
- Draft rev2: integrity ok (90/90), H.264 640×360 6 fps 15.0 с, 2 158 611 байт,
  AAC stereo 48 кГц; expected cuts `21→22`, `63→64` найдены; unexpected jumps
  **нет**; `underexposed` major кадры 64, 77, 90; verdict `needs_fix`;
  `suggested_corrections=0`.
- Художественную приёмку картинки/звука выполняет Дмитрий; в отчёте она не
  подменяется техническим QA.

## Тесты

- DSM целевой набор 11 файлов (включая `test_storyboard_p6_1/2/3`, роли,
  doorman, маршруты): **154 passed, rc=0** за 8.33 с —
  `p6-evidence/dsm-p63-tests.txt/.xml`.
- Изменения ролей перед прогоном потребовали восстановить guardrail «НЕ `coder`»
  в `doorman.yaml`; после этого тесты зелёные.
- Cinema: исполняемый код не менялся; полный прогон `tests` — **65 passed,
  rc=0** (229.55 с), `p6-evidence/cinema-p63-tests.txt`.

## Доказательства P6.3

`/home/ai-line/Projects/dsm/p6-evidence/`:
`p63-chat-{create,approve,draft,storyboard-draft,edit,rev2-draft}.{sse,json}`,
`p63-order.txt`, `p63-rev1-storyboard.json`, `p63-rev2-storyboard.json`,
`p63-approve2.json`, `p63-artifacts.json`, `p63-rev2-preview-artifacts.json`,
`p63-draft1-qa.json`, `p63-draft2-qa.json`, `p63-usage.json`,
`p63-traces.json`, `p63-summary.json`, `dsm-p63-tests.txt/.xml`,
`cinema-p63-tests.txt`.

## Ограничения и честные пометки

- Final не запускался; требуется отдельная явная команда пользователя
  «Разрешаю финальный рендер версии 2 проекта sbp_9e55320407d7» (draft показан).
- Автоматический QA-цикл коррекций для storyboard не подключён: лимит 2 указан
  в capabilities/промпте, но фактических автоматических коррекций не было
  (`suggested_corrections=0`); правка была пользовательской адресной.
- Первый approval-таск rev1 остановился `no_progress` из-за повторного `get`
  после авто-enqueue (промпт исправлен на один `get`). Первый запрос показа
  черновика ушёл в технический P5 из-за устаревшего промпта Doorman (промпт
  исправлен, backend/worker перезапущены); storyboard-состояние не пострадало.
- UX согласования: при неоднозначности нужен `project_id`; удобство отложено.
- В ответе ассистента rev2 есть опечатка в ID кадра 42; авторитетен ID в БД
  `d3395c39-e76d-4eb3-9f09-660a6b7e041d`.
- Токены: специалисты и provenance ревизий записаны; `cost_usd=null`
  (прайс не настроен), coordinator tokens в трассировках не записаны.

## Откат

Вернуть изменённые файлы DSM к состоянию после P6.2: `backend/models.py`,
`backend/services/storyboard.py`, `backend/mcp_servers/cinema_storyboard.py`,
`backend/roles/cinema_creative_director.yaml`, `backend/roles/doorman.yaml`,
`backend/tests/test_storyboard_p6_*.py`; удалить/не использовать
`cinema_storyboard_final_approvals`; перезапустить backend/worker. Cinema не
менялся. Перед откатом убедиться в отсутствии активных задач/рендеров.

**Следующий шаг:** остановиться на ревью P6.3. Final — только после отдельного
решения пользователя; P6 в целом не считать завершённым.
