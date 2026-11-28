# Восстановление worker и Replay

29 ноября 2026 года, ветка `codex/recovery-replay`. Объём определяется [R04, R06, R11 и R12](TECHNICAL_SPEC.md).

## Восстановление и запись

- Аварийные сценарии останавливают отдельный worker после отправки запроса провайдеру или запуска Runner. После истечения lease другой worker сохраняет `uncertain`, блокирует запуск и создаёт Decision. Fencing отклоняет запоздалый результат. Неизвестные токены и расходы остаются `null`. Тест Runner проверяет завершение собственного дочернего процесса. [Тесты потери worker](../apps/backend/tests/test_worker_recovery.py)
- Replay загружает согласованный снимок завершённого запуска и события до его курсора. Чистая проекция сверяет полный снимок с журналом, включая артефакты, Decision, usage, QA, доставку и preview. При задержке браузера проигрыватель применяет все наступившие события по порядку. [Проверки Replay](../apps/frontend/src/state/replay.test.ts)
- Интерфейс показывает метку Replay, исходный запуск, время, скорость, статус паузы и позицию. Вкладки выводят данные на текущем событии. Браузерная проверка отслеживает запросы platform API и сравнивает сохранённое состояние до и после просмотра. [Сквозной сценарий](../tests/e2e/replay.spec.ts)
- ZIP собирается в `REPEATABLE READ READ ONLY`. Он содержит `snapshot.json`, `events.jsonl`, `traces.jsonl`, файлы артефактов и manifest с SHA-256. Replay передаёт `expected_seq`. После обновления журнала API возвращает 409, и интерфейс предлагает загрузить запись заново. Проверка redaction исключает содержимое, требующее изменения исходных байтов, и отклоняет конфликт с идентификаторами или схемой аудита. [Тесты экспорта](../apps/backend/tests/test_run_export.py)

## Короткий показ

1. В CodeHead открыть завершённый `clinic-v4` и выбрать «Открыть Replay». Поставить скорость 4×, проследить смену ролей, приостановить и продолжить запись. В конце открыть QA, проверки, пакет DevOps и попытки ролей.
2. Скачать запись. В manifest сверить курсор, число артефактов и SHA-256. В `traces.jsonl` посмотреть сохранённые ответы и причину остановки каждой попытки.
3. Перейти к исходному запуску, открыть вкладку Preview и запустить подготовленный пакет. После health-check открыть клинику, создать запись для учебного врача и пациента, обновить страницу и сверить журнал приёмов.

Для показа стандартный сценарий с тестовым провайдером прошёл в отдельной схеме `codehead_test`. Запуск завершился в `succeeded` с 61 событием, 28 артефактами и 7 trace. Исходники Clinic имеют происхождение `test_injected`, каркас — `template`. Preview и `/health` вернули HTTP 200. После повторного открытия в клинике сохранился учебный приём. Проверены SHA-256 ZIP доставки, байты файлов аудита и равенство выгруженного снимка сохранённому. [Пакет Clinic](../.data/reports/clinic-showcase-20261128-223907/clinic-demo.zip) · [ZIP записи](../.data/reports/clinic-showcase-20261128-223907/clinic-replay-audit.zip) · [Журнал приёмов](../.data/reports/clinic-showcase-20261128-223907/clinic-demo.png)

## Команды проверки

| Команда | Вывод |
|---|---|
| `npm run test:backend` | `673 passed in 619.73s` до дополнительных правок экспорта |
| `npm run test:backend -- apps/backend/tests/test_run_export.py apps/backend/tests/test_worker_recovery.py` | `18 passed in 31.17s` после правок |
| `npm run check` | Ruff и TypeScript прошли, контракты совпадают, `422 passed` |
| `npm run build` | `built in 1.96s` |
| `npm run test:e2e -- --with-worker tests/e2e/replay.spec.ts tests/e2e/preview.spec.ts` | `3 passed (4.2m)` в [Playwright](../.data/reports/e2e-1795898372190/html/index.html) |
| `npm run test:e2e` | `24 passed (6.0m)`, `14 skipped` для сценариев с worker в [Playwright](../.data/reports/e2e-1795898649589/html/index.html) |

Playwright сохранил кадры Replay при [1366 px](../.data/reports/e2e-1795898372190/results/replay-plays-a-full-Clinic-2a65e-executing-another-operation/replay-1366.png) и [430 px без WebGL](../.data/reports/e2e-1795898372190/results/replay-plays-a-full-Clinic-2a65e-executing-another-operation/replay-430.png). При проверке текущего показа API вернул 200 для ZIP с курсором 61 и 409 для устаревшего курсора.

## Карта приёмки

| Критерии | Доказательство или оставшаяся проверка |
|---|---|
| A01, A14 | Учебный Clinic ZIP проходит сборку, smoke и запуск preview. Фактический результат отдельного Live-прогона проверяется на его собственном пакете. [PREVIEW_REPORT](PREVIEW_REPORT.md) |
| A02 | Требуется успешный Live с семью реальными вызовами и проверкой использования результатов ролей. |
| A03 | Версионируемый HTTP-профиль, разделённые области записи и проверки столкновений базовых хэшей. [CLINIC_REPORT](CLINIC_REPORT.md) |
| A04, A05 | Реальный внешний HTTP suite дал red → green и отдельный проход с блокировкой после двух repair. [QA_REPORT](QA_REPORT.md) |
| A06 | Проверены бюджет и диагностика тестового workflow. Ошибки настройки и ответа реального провайдера входят в проверку Live. [WORKER_REPORT](WORKER_REPORT.md) |
| A07, A08, A16, A17 | Восстановление из PostgreSQL, дедупликация команд, запуск из lockfiles и граница локального API. [STAGE_01_REPORT](STAGE_01_REPORT.md) |
| A09 | Аварийные сценарии worker и Runner, открытое Decision и отклонение старых результатов. [Тесты восстановления](../apps/backend/tests/test_worker_recovery.py) |
| A10 | Та же TypeScript-проекция для просмотра записи и проверки префиксов на пяти сохранённых снимках. В ZIP совпадают ID, курсор, фактические даты и usage сохранённого снимка. [Сквозная проверка](../tests/e2e/replay.spec.ts) |
| A11 | Десять зон, семь ролей, day/night, выбор на сцене и просмотр реальных артефактов запуска. Анализ качества движения относится к визуальной приёмке. [UI_ANIMATED_ATELIER_REPORT](UI_ANIMATED_ATELIER_REPORT.md) |
| A12 | Версионирование Decision и продолжение ожидающей ветви проверены в цепочке PM → Architect → CTO. [WORKER_REPORT](WORKER_REPORT.md) |
| A13 | Внешние проверки выполняются на свежей SQLite и из отдельного rootdir. Смена хэша инвалидирует доказательства. [RUNNER_REPORT](RUNNER_REPORT.md) |
| A15 | Replay доступен при готовой БД. Live и память явно помечены по доступности, неизвестный usage остаётся неизвестным. [Тесты возможностей](../apps/backend/tests/test_run_export.py) |
| A18 | Redaction и secret-canaries проверены в сохранённых попытках, логах и ZIP. [Тесты аудита](../apps/backend/tests/test_run_export.py) |

Для Live остаются провайдер, модель, предел расходов и длительность. Для титульного листа остаются реквизиты и методичка. [R10](TECHNICAL_SPEC.md#r10) · [Реквизиты курсовой](COURSEWORK_DETAILS.md)
