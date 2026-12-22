# P6.3-UX (DSM) — простой диалог и видимый результат

**Статус:** реализовано и проверено в реальном UI DSM; **P6.3 ждёт ревью**, настоящий
`final` не запускался, автоматическая QA-коррекция остаётся открытой задачей P6.3.
Полный отчёт: `/home/ai-line/Projects/cinema-mcp/REPORT-P6.3-UX.md`.
Доказательства: `/home/ai-line/Projects/dsm/p6-evidence/p63-ux/`,
`p6-evidence/dsm-p63-ux-tests.txt/.xml`.

## Что изменено

- `backend/models.py`: `CinemaStoryboardProposal`, `CinemaStoryboardProposalEvent`,
  `CinemaStoryboardPreview`.
- `backend/services/storyboard_ux.py`: устойчивые предложения draft/final,
  идемпотентные события согласия (кнопка/чат), серверная привязка короткого
  `ОК/ок/OK/ok/да/давай` к беседе+пользователю+proposal/revision/hash, отказ для
  вопросов/цитат/условий/отрицаний; автоматическая публикация preview,
  read-only QA, версии/diff, честный прогресс; `conversation_agent_context(...)` —
  системный контекст только проектов текущей беседы, чтобы правка обычными
  словами работала без `project_id`; `_build_script`, `_frame_action`,
  `_motion_note`, `_enrich_preview_frames` — сценарий с таймингом, фазы
  «Начало/Середина/К концу», подписи действий под кадрами и предупреждение о
  слабом движении камеры.
- `backend/api/storyboard_ux.py`: `GET /storyboard/conversations/{id}`,
  `POST /storyboard/proposals/{id}/decide`.
- `backend/main.py`: перехват короткого согласия в `/agent/run` до LLM +
  инъекция контекста текущей беседы.
- Next.js: `components/chat/storyboard-workspace.tsx` (карточки-схемы и шкала,
  блок «Сценарий с таймингом», подписи действий под каждым кадром, прогресс,
  `<video>`/кадры, версии/архив/изменения, QA-замечание, кнопки draft/final,
  prefill правок), встраивание в `chat-interface.tsx`, прокси
  `/api/storyboard/**`, проброс cookie в `/api/chat`, Range/206 для видео.
- `backend/roles/cinema_writer.yaml`, `cinema_cinematographer.yaml`,
  `cinema_creative_director.yaml`: `purpose` должен описывать действие и его
  изменение; оператор выбирает заметное движение (dolly ≥20% радиуса, arc
  20–30°, static только по явной просьбе); режиссёр проверяет различимость
  контрольных кадров и отвечает таймингом. YAML оставлены каноническими.
- `backend/tests/test_storyboard_p6_3_ux.py`: 19 тестов.

## Проверено в реальном UI

- План до рендера: 3–5 схем-карточек с подписью «Схема кадра — не готовый
  рендер», шкала 15 с (`01-plan-cards.png`).
- Короткое «ОК» в чате: `sbp_1686b6e07c8a`, `job_e7136dae8f59`; плеер появился
  сам (`07-ok-auto-player.png`).
- Кнопка draft: `sbp_e5004d5c9a8b` / `job_94fde31ca619`,
  `sbp_022d12c212cf` / `job_62abfd61821a`; прогресс `02-draft-progress.png`,
  плеер/кадры `03-draft-player-auto.png`; клик по кадру 22 → 3.5 с
  (`03b-player-frame22.png`), `seekable=[0,15]`, `audioDecodedBytes=13890`.
- Основной P6.3 `sbp_9e55320407d7` (`review rev2`): версии/изменения/архив,
  QA-замечание «Проверка отмечает тёмный кадр», prefill «Исправить свет» и
  «Изменить план» (`04`–`06`).
- Реальная правка без `project_id` в беседе `4aaccbf4-…` (`sbp_84303d16aae6`):
  «Второй план спокойнее и длиннее, общую длительность сохранить» → rev2
  `cb79dbc5315e64b76ca5ee1017cc429184894ac3bb0315b7e7cf82a707ea18b1`; реальное
  «ОК» → `chat:7dcb01c5-…`, ровно один новый draft `job_a978a3d2d737`; оба
  draft `succeeded`; плеер rev2 появился автоматически (`08`, `09`).
- Сценарий с таймингом и подписи кадров: `10-script-timeline.png` (логлайн,
  шаги `00:00.0–00:03.5` / `00:03.5–00:10.5` / `00:10.5–00:15.0`, действие,
  камера, предупреждение о слабом движении), `11-frame-actions.png` (9 подписей
  «Начало/Середина/К концу плана…»), `script-checks.json`. Текущие три плана
  `sbp_9e55320407d7` rev2 честно помечены «кадры будут мало отличаться»;
  новый рендер/revision без разрешения не создавались.
- Старый ожидающий проект `sbp_2a08ae3fec2b` в другой беседе не мешал.
- `final_approvals=0` и final-заданий нет во всех затронутых проектах;
  `auto_corrections_applied=0`.

## Тесты и ограничения

- DSM целевой набор 12 файлов: **173 passed, rc=0** (19 UX-тестов, включая
  тест сценария/фаз кадров); `tsc` — в изменённых файлах ошибок нет
  (`p63-ux/tsc.txt`).
- Cinema runtime не менялся; полный прогон 65 passed из P6.3 в силе.
- Автоматический QA-цикл коррекций не подключён; настоящий final — только по
  отдельному реальному разрешению пользователя на revision/hash после показанного
  draft. P6 в целом не считать завершённым до ревью.
