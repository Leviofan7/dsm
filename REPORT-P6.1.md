# P6.1 (DSM) — творческая команда, контракт раскадровки, версии и согласования

**Статус:** P6.1 выполнен в DSM и проверен через настоящий чат; исправлены дефекты
из `REVIEW-P6.1.md` (строгая команда согласования/отмены и контекст задачи),
возвращён на повторное ревью. **P6.2 не начинался.**
Рендер по раскадровке не запускался (`render_jobs` 10 → 10).

- **Полный отчёт:** `/home/ai-line/Projects/cinema-mcp/REPORT-P6.1.md`
  (дублируется этот краткий отчёт в DSM).
- **Контракт:** `backend/storyboard/v1/schema.json`, `example.json`, `README.md`
  (`cinema/storyboard/v1`: 3–5 планов, 15000 мс, 16:9, [start,end), камера
  static/dolly/arc в сферических координатах, свет, только cut, аудио preset,
  hash исполняемой части, frame mapping 31/61/121 и 90/180/360).
- **Capabilities:** `backend/services/storyboard.py` — `render.available=false`,
  `orbit_storyboard` planned P6.2; `cinema_storyboard_enqueue_render` возвращает
  `STORYBOARD_RENDER_UNAVAILABLE` и не создаёт job; старый orbit не подменяет
  раскадровку.
- **Роли:** `cinema_creative_director` (координатор, 9 storyboard-инструментов +
  `delegate_task` к 4 специалистам), `cinema_writer`, `cinema_cinematographer`,
  `cinema_art_director`, `cinema_editor_sound` (только capabilities);
  `cinema_director` — «Технический режиссёр Cinema», ID/API P5 сохранены.
- **Оркестрация:** ограниченный встроенный `delegate_task` в стандартном цикле:
  project_id обязателен, только цели из `delegate_to`; бюджет 1 базовый вызов
  каждому специалисту + ≤2 extra; на специалиста создаются `AgentSubtask` и
  `ExecutionTrace`, usage пишется в `cinema_storyboard_usage` (`cost_usd=null`).
  Специалистам передаются только бриф/capabilities/нужный контекст, без истории.
- **Хранение/состояние:** 5 таблиц `cinema_storyboard_*`; состояния
  `brief→planning→awaiting_approval→approved→rendering→review→completed` +
  `failed/cancelled`; версии неизменяемы, правка shot создаёт revision+1 и снимает
  pending; approval привязан к project_id+revision+hash и реальной текущей
  `AgentTask`; cancel требует явной команды и блокирует поздние вклады.
- **Исправление по `REVIEW-P6.1.md`:** согласие/отмена принимаются только по
  явной команде во **всём** сообщении пользователя (`Одобряю версию N
  [проекта sbp_...]`, `Отмени проект [sbp_...]`). Цитаты, вопросы, условия,
  отрицания и многофразовые сообщения состояние не меняют; отсутствие или
  несовпадение task-контекста — отказ (`TASK_CONTEXT_MISMATCH` для подмены
  `user_text`); при нескольких активных проектах нужен явный `project_id`
  (`CANCEL_AMBIGUOUS`/`CANCEL_PROJECT_MISMATCH`).
- **Реальный чат:**
  - create task `dc5f7f27-90a6-4618-8ef6-23c917e990f8` → project
    `sbp_2a08ae3fec2b` rev1 `7bc0f7fd…` awaiting_approval; артефакты plan
    `b02118fd-479c-43d7-b8c0-90d688ff5be7`, JSON `0bbd7db8-e6df-40f7-abee-727004391135`;
  - approve task `54ae91eb-921c-4a1e-84bf-3ae4245a4662` → `approved`, decided_by
    `user`, «Одобряю версию 1»; рендер не запущен;
  - edit task `5d79c129-8909-4901-bfce-07d6d772f842` («второй план спокойнее и
    длиннее, сохранить общую длительность») → rev2
    `d6cd189e24b7873a63340f463361aa1f019ec349de9a4422e8a6734b31ffc635`,
    awaiting_approval; `detail_intrigue` 4000→3500, `core_reveal` 5000→6000
    (arc 60°→36°, key 1.25→1.10/205°), `earth_scale` 6000→5500, сумма 15000;
    старые rev1 и её approval сохранены; артефакты plan
    `0c68d133-662b-4870-ac4c-b578aad5ab52`, JSON `b553cea0-b55d-47c3-bffe-c14b8d306454`.
- **Инцидент маршрутизации:** до фикса Doorman ответил сам и выдумал rev2 (task
  `c7af2975-…`, БД не изменилась). Исправлено в
  `backend/agent/roles_impl/base_agent.py` (`storyboard_followup_requested` +
  force-retry с `delegate_task(cinema_creative_director)`); повторный реальный
  запрос прошёл корректно (`p6-evidence/chat-edit-fabricated-pre-fix.sse` vs
  `chat-edit.sse`).
- **Тесты после ревью:** `backend/tests/test_storyboard_p6_1.py` — **22 passed**
  (16 исходных + 6 новых регрессий); целевой DSM-набор (9 файлов) —
  **141 passed, rc=0** (6.94 с; `p6-evidence/dsm-p6-review-tests.txt/.xml`).
  Предыдущие 135 passed сохранены как `dsm-p6-tests.txt/.xml`. Полный DSM после
  исправления не перезапускался; в предыдущем прогоне 376 passed / 7 failed в
  codex-тестах (`dsm-full-tests.txt`) — **baseline до P6.1 не сохранялся,
  поэтому доказанно «существовавшими ранее» их называть нельзя**. Cinema runtime
  не менялся; полный Cinema — **52 passed, rc=0** (`cinema-full-tests.txt`).
- **Доказательства:** `/home/ai-line/Projects/dsm/p6-evidence/` (`p6-summary.json`,
  SSE create/approve/edit, `storyboard-rev1/2.json`, `plan-rev1/2.md`,
  `contributions-rev1/2.json`, `dsm-p6-review-tests.txt/.xml`, тесты).
- **Откат:** §12 полного отчёта `cinema-mcp/REPORT-P6.1.md`; данные
  `cinema_storyboard_*` можно оставить/удалить после бэкапа; Cinema-код/seed/orbit
  не менялись.
- **Следующий шаг:** возвращено на повторное техническое ревью P6.1. **P6.2 не
  начинать** до принятия контракта/оркестрации.
