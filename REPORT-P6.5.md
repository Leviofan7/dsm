# P6.5 — три варианта, критик по изображениям и выбор пользователя

## Что сделано

1. **Три варианта с разной драматургией** — `backend/services/storyboard_variants.py`:
   - `cinema_creative_director` (heavy) за **один** вызов возвращает ровно 3 варианта;
   - у каждого свой `title`, `dramaturgy`, `logline`, `visual_intent`; код дополнительно
     требует разные `(title, dramaturgy)` и не пропускает дубли;
   - каждый вариант — ровно 3 плана (чтобы control-профиль 6 fps / 9 кадров дал
     начало / середину / конец каждого плана), сумма 15000 мс;
   - каждый вариант проходит контракт `cinema/storyboard/v1` и все жёсткие гейты P6.4
     (`dolly ≥ 20%`, `arc ≥ 20°`, `key ≥ 0.5`, без повтора движения соседей,
     не больше одного `static`, разрешения пользователя из `CinemaStoryboardUserPolicy`);
   - при отказе гейта — `VARIANT_GATE_FAILED`, без повторных генераций/циклов.

2. **Дешёвые control-кадры для каждого варианта**:
   - `profile="control"` (640×360, 6 fps, 3 samples) через существующий Cinema bridge;
   - `_desired_frames()` выбирает ровно 9 кадров: `start / middle / end` каждого из 3 планов;
   - после публикации собирается contact sheet 3×3 (строки — планы, столбцы — начало /
     середина / конец) и сохраняется артефактом;
   - **найденный в e2e баг:** `Artifact` дедуплицирует одинаковые байты внутри задачи,
     из-за чего одинаковые кадры `static`-плана теряли отдельные карточки (7 из 9).
     Добавлен явный `dedup=False` для P6.5 (`artifacts.save_file` / `publish_preview`),
     теперь `control_frames` всегда содержит все 9 ссылок.

3. **Критик получает ТОЛЬКО бриф и реальные изображения**:
   - `build_critic_messages()` собирает base64 JPEG/PNG для каждого contact sheet
     (`images` у Ollama, `image_url` data URI у OpenAI, `image` base64 у Anthropic);
   - `verify_critic_payload()` кодом проверяет наличие изображений, magic bytes JPEG/PNG,
     количество и размер; при отсутствии картинок — `CRITIC_VISION_PAYLOAD_MISSING`,
     при модели без `supports_vision` — `CRITIC_VISION_REQUIRED`;
   - в сообщениях критика нет `logline` / `visual_intent` / `purpose` / пояснений режиссёра —
     только бриф, инструкция «оценивай только изображения и бриф» и три contact sheet;
   - критик возвращает строго `{selected_variant: 1..3, weak_spot: "..."}`, результат
     сохраняется в `CinemaStoryboardVariantSet` вместе с `payload_meta` (count, bytes, sha256).

4. **Пользователь видит все три и может выбрать другой**:
   - `GET /storyboard/conversations/{id}` отдаёт `project.variant_set` с тремя вариантами,
     кадрами, contact sheet, рекомендацией и слабым местом;
   - `POST /storyboard/variants/{set_id}/select` сохраняет выбор пользователя отдельно от
     рекомендации критика (`user_selected_variant_id`, `differs_from_critic`);
   - UI (`components/chat/storyboard-workspace.tsx`): кнопка «Сделать 3 варианта»,
     три карточки с contact sheet, метками «критик»/«выбран», кнопкой «Выбрать другой»;
   - прокси-маршруты Next: `app/api/storyboard/projects/[id]/variants/route.ts`,
     `app/api/storyboard/variants/[id]/route.ts`, `.../[id]/select/route.ts`.

5. **Модели и режим**:
   - режиссёр: `cinema_creative_director` **heavy** → `deepseek-chat`
     (DeepSeek, один вызов на все 3 варианта);
   - критик: `cinema_critic` **heavy** → `qwen2.5vl-vision` (`qwen2.5vl:7b`, локальная
     vision-модель, провайдер `ollama_vision`, `http://host.docker.internal:11435`);
   - роли специалистов и остальные настройки не менялись;
   - **одна итерация, без циклов**: один вызов режиссёра → валидация → 3 control-рендера →
     один вызов критика; при ошибке — `failed`, повторов нет;
   - ограничение окружения: облачные vision-ключи (Gemini/Anthropic/OpenAI) отсутствуют;
     локальный `qwen3.8:latest` 27B на CPU слишком медленный, поэтому heavy-критик —
     `qwen2.5vl:7b`. Это heavy-маршрут с реальным зрением; при появлении облачного
     vision-ключа достаточно поменять `cinema_critic.heavy.models` в `agent_configs.json`;
   - для доступа из контейнера к Ollama на хосте поднят TCP-форвардер
     `0.0.0.0:11435 → 127.0.0.1:11434` (`socat TCP-LISTEN:11435,fork,reuseaddr,bind=0.0.0.0 TCP:127.0.0.1:11434`);
     после перезапуска хоста его нужно запустить снова.

## Сначала проверено, что критик реально видит изображения

- **Живой probe** (`p6-evidence/p65/vision-probe.json`): `qwen2.5vl:7b` через
  `build_critic_messages()` получил один реальный contact sheet (1 изображение,
  127 795 байт, `verified=true`), 74.73 с, 1220/31 токенов. Ответ:
  > «На изображении виден спутник с солнечными панелями и камерой, летящий над Землей.»
  Это описание реального изображения, а не пересказ текстового промпта.
- **В живом P6.5 прогоне** (`p6-evidence/p65/result.json`):
  `critic_payload_verified=true`, `critic_payload_meta = {image_count: 3,
  image_bytes_total: 351 254, verified: true}`, sha256 первых листов:
  `f9d6b69e76d0…`, `c69b25b0dd9c…`, `637752759c38…`;
  тексты сообщений критика не содержали `logline`/`visual_intent`/`purpose`.
- **Тесты** отдельно запрещают обход:
  `test_p65_critic_requires_real_images_and_vision_model` — текстовая модель даёт
  `CRITIC_VISION_REQUIRED`, сообщение без картинок — `CRITIC_VISION_PAYLOAD_MISSING`;
  `test_p65_three_variants_control_frames_critic_images_and_user_select` проверяет
  реальные base64-изображения и отсутствие пояснений режиссёра в сообщении критика.

## Живой end-to-end

Проект `sbp_85d4fea31ec0`, задача `146347fc-550e-4bb3-a4ab-821ae685ab93`,
беседа `52bc3c14-c470-4755-8463-8ba6cd147411`, набор `svs_b112d43d3f70`.

| Вариант | Драматургия (кратко) | Кадры | Гейты P6.4 |
|---|---|---|---|
| 1 «Один спутник — один мир» | восходящее напряжение: деталь → механизм → масштаб Земли | 9/9 | motion 1.615, min key 0.90, повторов 0, static 0 |
| 2 «Взгляд с орбиты» | обратный порядок: Земля → спутник → предельная деталь | 9/9 | motion 1.174, min key 0.70, повторов 0, static 1 |
| 3 «Эхо сигнала» | разоблачение: наблюдение → переворот значения финала | 9/9 | motion 1.426, min key 0.85, повторов 0, static 0 |

- Все три варианта имеют по 3 плана и по 9 контрольных кадров
  (`start/middle/end` каждого плана); у всех `adjacent_repeat_count=0`.
- Критик (`qwen2.5vl-vision`, 3 изображения, 3721/50 токенов, 213.99 с) выбрал
  **вариант 2** и назвал слабое место:
  > «недостаточное изменение позиции спутника между планами, что затрудняет восприятие динамики»
- Пользовательский выбор проверен живьём: `sv.select_variant(..., variant_index=1)`
  сохранил выбор **варианта 1** при рекомендации критика **2**
  (`selection.differs_from_critic=true`); `ui-state.json` содержит все 3 варианта,
  `is_selected` только у варианта 1.
- Одна итерация: в логе один вызов режиссёра и один вызов критика; циклов/повторов нет.
  Тест `test_p65_gate_failure_rejects_without_loops` фиксирует отсутствие повторов при
  отказе гейта.

## Три contact sheet рядом

Файл: `p6-evidence/p65/three-contact-sheets-side-by-side.jpg`
(отдельные листы: `variant-1-contact-sheet.jpg`, `variant-2-contact-sheet.jpg`,
`variant-3-contact-sheet.jpg`; подписи ASCII: `shot N | start/middle/end | frame M`).

![Три contact sheet рядом](p6-evidence/p65/three-contact-sheets-side-by-side.jpg)

## Время и стоимость против одного варианта

Замеры живого прогона (`timings` / `cost` из `result.json`; DeepSeek — оценка по токенам,
локальный критик — 0 USD):

| Этап | 3 варианта (факт) | На один вариант (средняя доля total/3) |
|---|---:|---:|
| Режиссёр (один общий вызов `deepseek-chat`) | 9.43 с, 3931/3007 ток., $0.004369 | 3.14 с, $0.001456 |
| Control-рендеры (3 задания, общий span) | 20.83 с (v1 20.26 / v2 20.39 / v3 20.53 с от постановки до публикации) | 6.94 с |
| Критик (один общий вызов, 3 изображения) | 213.99 с, 3721/50 ток., $0.000000 | 71.33 с, $0 |
| **Итого** | **244.46 с, $0.004369** | **81.49 с, $0.001456** |

Пояснение к сравнению: режиссёр и критик — общие вызовы на весь набор, поэтому
`one_variant_average = total / 3` — это доля стоимости/времени на один вариант, а не
отдельный одиночный прогон. Для ориентира по одному варианту: один вызов vision-критика
по одному contact sheet в probe занял **74.73 с**, а три control-рендера вместе — **20.83 с**
(все три задания ставятся в очередь одновременно). В P6.4 отдельный одиночный прогон не
инструментировался таймерами, поэтому сравнивать с ним wall-clock напрямую некорректно.

## Новая просьба о движении заменяет сохранённую

Проверено тестом `test_p65_new_motion_request_replaces_saved_constraint` (P6.5):
- первая задача: `План 1: сделай приближение` → в `CinemaStoryboardUserPolicy` сохранено
  `required_motion="dolly_in"` для `v1_s1`;
- новая задача: `План 1: сделай отдаление` → `_resolve_user_policy()` **заменил**
  сохранённое требование на `required_motion="dolly_out"`, evidence обновился;
- в БД осталась одна запись constraint (не два конфликтующих), `updated_by_task_id`
  указывает на новую задачу.

## Проверка и тесты

- `tests/test_storyboard_p6_5.py` — 6 тестов:
  три варианта + 9 кадров start/mid/end + критик по реальным изображениям + выбор
  пользователя; отказ гейта без циклов; запрет текстового критика и проверка vision;
  ровно 9 кадров start/mid/end; замена сохранённого motion constraint новой просьбой;
  `dedup=False` для одинаковых control-кадров.
- `pytest tests/test_storyboard_p6_5.py tests/test_storyboard_quality_gates.py tests/test_storyboard_p6_3_ux.py`
  → **39 passed** в рабочем дереве.
- Полный `pytest tests -q`: **434 passed, 7 failed** за 24.96 с в рабочем дереве; все 7
  падений — в `test_codex_mcp.py` / `test_codex_subscription.py` из-за уже имевшихся
  локальных codex-правок (не P6.5; `p6-evidence/p65/pytest-full-working-tree.txt`).
- **Чистый HEAD** (архив `HEAD` без локальных codex-правок, с P6.5):
  **435 passed** за 24.03 с (`p6-evidence/p65/pytest-clean-head.txt`).
- Коммит P6.5 в `main`: `feat(storyboard): P6.5 three dramaturgy variants and vision critic`;
  codex-правки оставлены unstaged и в коммит не входят.
- `python -m py_compile` изменённых backend-файлов — OK.
- `npx tsc --noEmit`: изменённые UI/route-файлы без ошибок; остались только прежние
  ошибки в `.next`, `file-tree.tsx`, `sources-dashboard.tsx` (`p6-evidence/p65/tsc.txt`).
- Evidence: `p6-evidence/p65/result.json`, `selection.json`, `ui-state.json`,
  `vision-probe.json`, `director-raw-response-v2.txt`, contact sheets; для чистоты
  contact sheets перегенерированы с ASCII-подписями из тех же 9×3 кадров.

## Найденные в ходе e2e дефекты и исправления

1. Первый вызов DeepSeek-режиссёра вернул текст «вызываю capabilities…» вместо JSON:
   промпт P6.5 теперь явно говорит, что инструменты недоступны, и содержит все
   разрешённые значения capabilities инлайн; один вызов стал возвращать валидные 3 JSON-варианта.
2. Дедупликация `Artifact` по sha256 склеивала одинаковые кадры (`static`-план) и
   `_publish_control_variant` видел 7 из 9 кадров; добавлен `dedup=False` для P6.5,
   закрыто тестом и повторным живым прогоном (9/9 у всех трёх вариантов).
