<!-- ralphex-base: 6a79b1f21715c8eceab2740ca5f2fbb3f4a78b59 -->

# Модульная архитектура CDT внутри одного Python-пакета

<!-- plan-slug: modular-python-core -->

## Цель

Разделить описание пайплайна, исполнение шагов, операции контекста и жизненный цикл запуска на модули с явной ответственностью. Сохранить один пакет `cdt-release`, установку через `pipx`, существующий Python SDK, CLI и совместимость записей запусков.

Результат — возможность независимо изменять и проверять отдельные части CDT, не переписывая связанные подсистемы. Ускорение работы не является обещанным результатом.

## Контекст

- `cdt/pipeline/config.py` объединяет модели конфигурации, YAML-парсер, загрузку плагинов, условия, интерполяцию и исполняемый `ConfiguredStep`.
- `cdt/pipeline/executor.py` исполняет последовательные и параллельные группы; для условий локально импортирует `config`, который сам импортирует executor.
- `cdt/pipeline/runner.py::run_configured_pipeline()` одновременно подготавливает пайплайн, восстанавливает состояние, создаёт контекст, управляет записью запуска, блокировкой, логированием, rollback и очисткой истории.
- `cdt/pipeline/context.py::PipelineContext` — dataclass с публичными изменяемыми полями. Плагины получают этот объект непосредственно через `cdt.sdk`; произвольная замена полей вложенными объектами нарушит совместимость.
- Контекст использует общий `RLock` для согласованного изменения состояния параллельных шагов и записи checkpoint.
- `cdt/runs.py` объединяет хранение записей, поиск истории, блокировки и `RunOutputRecorder`, подменяющий stdout/stderr.
- `cdt/cli_commands/run.py` содержит не только CLI-проверки и подтверждение, но и оркестрацию captured-запуска.
- Владельцы ресурсов различаются: обычный запуск, supervisor foreground capture и detached worker. Дочерние процессы не должны создавать дополнительные записи или захватывать блокировку владельца.
- `cdt/foreground_run.py` уже отделяет POSIX-захват и завершение процессов от pipeline executor.
- Существуют pytest-проверки конфигурации, SDK, execution, resume, статусов, release rollback, capture, retention и маскирования секретов. Некоторые проверки привязаны к текущим внутренним путям monkeypatch.

## Объём работ

- Разделение статического описания и исполняемой конфигурации.
- Выделение подготовки пайплайна и восстановления запуска.
- Выделение операций записи статуса, rollback и измерений из `PipelineContext`.
- Отделение записи логов от хранилища запусков.
- Отделение жизненного цикла обычного запуска и capture-оркестрации от соответствующих точек входа.
- Совместимые фасады для существующих интерфейсов, регрессионные проверки и документация направлений зависимостей.

## Вне объёма

- Rust, IPC, отдельные процессы для плагинов и отдельные устанавливаемые пакеты.
- Новые зависимости, менеджер плагинов, автоматическая установка интеграций.
- Изменение CLI, схем YAML/JSON, правил retry, resume, подтверждения production или обработки сигналов.
- Переписывание интеграций в `cdt/services/` и `cdt/steps/`.
- Универсальный контейнер зависимостей, event bus, новый общий runtime для всех режимов.
- Полное устранение Typer из внутренних ошибок: существующие типы и представление ошибок сохраняются.

## Шаги реализации

### Task 1: Зафиксировать совместимость внешних интерфейсов

**Files:**
- Modify: `tests/test_pipeline_registry.py`
- Modify: `tests/test_pipeline_context.py`
- Modify: `tests/test_pipeline_config.py`
- Modify: `tests/test_pipeline_status_file.py`
- Modify: `tests/test_pipeline_resume.py`
- Modify: `tests/test_run_record_regressions.py`
- Modify: `tests/test_examples.py`

- [x] Дополнить существующие тесты недостающими проверками импорта и использования `cdt.sdk`, `cdt.pipeline`, `PipelineContext`, `ConfiguredStep`, `run_configured_pipeline` и `RunOutputRecorder` через прежние пути.
- [x] Зафиксировать используемый контракт конструктора контекста, прямого чтения и присваивания публичных полей, изменения коллекций и вызова методов из пользовательского шага.
- [x] Зафиксировать существенные поля status/checkpoint, зеркальную запись и восстановление существующих JSON-данных; исключить из точных сравнений только недетерминированные значения времени и идентификаторов.
- [x] Проверить сохранение режима `record_run=False`, отсутствия двойной записи запуска и разграничения владельцев блокировки.
- [x] Использовать временные каталоги и локальные тестовые плагины, без сетевых запросов и публикаций. Существующая реализация должна проходить добавленные проверки.

### Task 2: Разделить статическую конфигурацию и исполнение настроенного шага

**Files:**
- Modify: `cdt/pipeline/config.py`
- Modify: `cdt/pipeline/executor.py`
- Modify: `cdt/pipeline/planning.py`
- Modify: `cdt/pipeline/preflight.py`
- Modify: `cdt/pipeline/validation.py`
- Create: `cdt/pipeline/specs.py`
- Create: `cdt/pipeline/conditions.py`
- Create: `cdt/pipeline/configured.py`
- Modify: `tests/test_pipeline_config.py`
- Modify: `tests/test_pipeline_executor.py`
- Modify: `tests/test_pipeline_plan.py`
- Modify: `tests/test_pipeline_error_ux.py`

- [x] Перенести dataclass-модели `StepSpec`, `SequenceSpec`, `ParallelSpec`, `InputSpec`, `PipelineSpec`, `PipelineConfig` и union-типы в `specs.py`, без изменения полей и конструкторов.
- [x] Перенести проверку и вычисление условий в `conditions.py`; перевести executor, planner и validation на прямые импорты из статических модулей.
- [x] Перенести `ConfiguredStep`, построение дерева runtime-шагов и интерполяцию в `configured.py`. Сохранить стабильные step id, свежий экземпляр шага на каждую retry-попытку, timeout capabilities и границы build timing.
- [x] Оставить YAML-парсинг и обработку пользовательских inputs в `config.py`. Сохранить прежние доступные имена моделей и runtime-интерфейсов через явные реэкспорты либо тонкие ленивые обёртки, не дублируя реализацию.
- [x] Устранить обратную runtime-зависимость executor от `config.py`; `specs.py` и `conditions.py` не должны зависеть от executor, контекста или CLI.
- [x] Перенести monkeypatch внутренних runtime-зависимостей в тестах на новые места определения, сохранив отдельные проверки старых импортов и неизменности поведения.

## Execution Notes

- `preflight.py` также переведён на прямые импорты статических моделей из `specs.py` (модуль перечислен в Files задачи; он использует только spec-типы).
- Паттерн имени input `_INPUT_NAME_RE` определён в `conditions.py` (нужен `validate_condition`) и импортируется в `config.py` для `_parse_input_spec`; единственное определение, без дублирования.
- Валидация задачи: `ruff check .` — проходит; `pytest tests/test_pipeline_config.py tests/test_pipeline_registry.py tests/test_pipeline_plan.py` — 165 passed; `pytest tests/test_pipeline_context.py tests/test_pipeline_executor.py tests/test_pipeline_error_ux.py` — 77 passed; полный `pytest` — 1460 passed, 1 failed: `tests/test_retention.py::test_cli_prune_confirm_updates_latest_marker_and_resolve_run`. Отказ не регрессия этой задачи: тот же тест падает на чистом базовом коммите `8d0e290` (проверено в отдельном worktree), причина — совпадение суффиксов run id внутри одной секунды в retention-тесте, вне изменённых областей.

### Task 3: Выделить подготовку пайплайна и восстановление состояния

**Files:**
- Modify: `cdt/pipeline/runner.py`
- Create: `cdt/pipeline/preparation.py`
- Create: `cdt/pipeline/resume.py`
- Modify: `tests/test_pipeline_resume.py`
- Modify: `tests/test_pipeline_status_file.py`
- Modify: `tests/test_runner.py`
- Modify: `tests/test_pipeline_error_ux.py`

- [x] Выделить подготовку: загрузка конфигурации, регистрация встроенных шагов, импорт явно указанных плагинов, выбор пайплайна, validation, проверка inputs и построение runtime-дерева.
- [x] Возвращать из подготовки небольшой типизированный результат с необходимыми runner данными; не создавать записи запусков, не запускать шаги и не добавлять автоматическое обнаружение плагинов.
- [x] Перенести разрешение resume selector, обход дерева, загрузку resume JSON и проверки восстановленных inputs, step id, artifacts и values checkpoint в `resume.py`.
- [x] Сохранить существующий порядок проверок и точку восстановления относительно создания записи запуска: ошибки resume должны по-прежнему получать текущие статус и диагностику.
- [x] Сохранить сигнатуру `run_configured_pipeline()` и используемую тестами совместимую обёртку `_restore_resume_status()`.
- [x] Проверить неоднозначные имена шагов, селекторы `name@id`, отсутствующие artifacts, несовпадение inputs, непригодный после redaction checkpoint и частично завершённые параллельные группы.

## Execution Notes

Задача 3 выполнена.

- `preparation.py::prepare_pipeline()` выполняет ровно прежнюю последовательность (load config → register builtins → load_plugins(config.plugins) → выбор пайплайна → validate_pipeline → validate_pipeline_inputs → configured_steps) и возвращает frozen dataclass `PreparedPipeline` только с `inputs` (нормализованный dict) и `steps`. `ConfiguredStep` в аннотации результата — type-only импорт, чтобы подготовка не тянула executor в runtime-графе.
- `resume.py` содержит `resolve_resume_selector()` (бывшая `_resolve_resume_from`, включая обход дерева `_flatten_steps` и помощники `_step_id`/`_step_name`/`_is_step_id`), `restore_resume_status()` (бывшая `_restore_resume_status`) и валидации inputs/step ids. `PipelineContext` в аннотации — type-only; `typer.BadParameter` сохранён как тип ошибок (устранение Typer — вне объёма).
- Порядок сохранён: селектор резолвится до создания записи запуска (preflight-ошибка без статус-файла), восстановление статуса — внутри try после создания записи, поэтому ошибки resume по-прежнему пишут exit code, строку лога, failed-статус и выполняют rollback.
- Совместимость: сигнатура `run_configured_pipeline()` не менялась; `_restore_resume_status()` осталась в `cdt.pipeline.runner` как тонкая обёртка над `resume.restore_resume_status` (тесты импортируют её оттуда); monkeypatch-цели `runner_module.ensure_run/acquire_run_lock/release_run_lock` и `cdt.pipeline.runner.CommandRunner` не переезжали; `run_configured_pipeline.__module__ == "cdt.pipeline.runner"` сохранён (проверка в `test_run_record_regressions.py`).
- Покрытие пункта о проверках: неоднозначные имена (`test_resume_from_parallel_name_fails_when_ambiguous`), отсутствующие artifacts (`test_run_resume_fails_when_restored_artifact_is_missing`), несовпадение inputs (`test_resume_rejects_continuation_with_different_version`, `test_resume_rejects_inputs_when_original_run_had_none`, `test_resume_accepts_matching_inputs`), непригодный после redaction checkpoint (`test_values_checkpoint_redaction_blocks_resume`), частично завершённые параллельные группы (`test_skip_completed_distinguishes_duplicate_anonymous_parallel_groups`, `test_resume_from_parallel_child_step_id_runs_only_selected_branch`) уже покрывались; добавлен отсутствовавший тест селектора `name@id` (`test_resume_from_parallel_qualified_name_id_selector_runs_selected_branch`, включая несовпадение имени) и тесты гарантий подготовки в `test_runner.py` (типизированный результат без side-эффектов; отсутствие записей запусков при неизвестном пайплайне и плохих inputs; без автоматического обнаружения плагинов).
- Валидация: `ruff check .` — проходит; `pytest tests/test_pipeline_resume.py tests/test_pipeline_status_file.py tests/test_runner.py` — 75 passed; `pytest tests/test_pipeline_config.py tests/test_pipeline_registry.py tests/test_pipeline_plan.py tests/test_pipeline_context.py tests/test_pipeline_executor.py tests/test_pipeline_error_ux.py` — 242 passed; `pytest tests/test_run_record_regressions.py tests/test_foreground_run.py tests/test_agent_release.py tests/test_retention.py` — 122 passed, 1 failed; `pytest tests/test_examples.py tests/test_steps_release.py tests/test_redaction.py tests/test_orca_status.py` — 67 passed. Отказ `tests/test_retention.py::test_cli_prune_confirm_updates_latest_marker_and_resolve_run` — тот же известный пре-существующий сбой (совпадение суффиксов run id в одну секунду): воспроизведён на чистом базовом коммите `8d0e290` в отдельном worktree при проверке этой задачи, вне изменённых областей.

### Task 4: Разделить операции контекста без изменения SDK

**Files:**
- Modify: `cdt/pipeline/context.py`
- Create: `cdt/pipeline/status.py`
- Create: `cdt/pipeline/rollback.py`
- Create: `cdt/pipeline/timing.py`
- Modify: `tests/test_pipeline_context.py`
- Modify: `tests/test_pipeline_executor.py`
- Modify: `tests/test_pipeline_status_file.py`
- Modify: `tests/test_pipeline_resume.py`
- Modify: `tests/test_runner.py`
- Modify: `tests/test_steps_release.py`

- [x] Сохранить `PipelineContext` как dataclass-фасад с прежними полями, сигнатурами и единственным источником изменяемого состояния. Не вводить вторые копии artifacts, timing, rollback или checkpoint.
- [x] Выделить построение status payload, безопасную сериализацию и атомарную запись основного и зеркального status в `status.py`.
- [x] Сохранить рекурсивную маскировку ключей checkpoint и правило `restorable=False` при изменении его содержимого redactor.
- [x] Выделить операции snapshot, именования и сохранения файлов, закрытия rollback boundary и восстановления в `rollback.py`; сохранить best-effort запись snapshot на диск и авторитетность копии в памяти.
- [x] Выделить операции начала и завершения build timing в `timing.py`, сохранив измерение всего настроенного вызова вместе с retry и задержками, а также обработку отмены.
- [x] Оставить координацию переходов состояния и работу `ScopedValues` в контексте. Вспомогательные модули принимают необходимые данные либо контекст через type-only импорт и не импортируют runner/executor.
- [x] Сохранить общий `RLock` и согласованность status/checkpoint: не делать снимок состояния вне существующей критической секции.
- [x] Проверить, что прямое изменение полей плагином отражается в последующем статусе и rollback; адаптировать тестовые часы без реальных ожиданий.

### Execution Notes

Задача 4 выполнена.

- `cdt/pipeline/timing.py`: `_now()`/`_monotonic()` (единственное определение, используется также контекстом и `status.py`) и операции `begin_build_timing`/`finish_build_timing` над живым контекстом. Контекст остаётся координатором: публичные методы обёрнуты `@_synchronized`, механика делегирована; call sites в `configured.py` не менялись, измерение по-прежнему охватывает весь настроенный вызов с retry/задержками и различает success/failed/cancelled.
- `cdt/pipeline/status.py`: `build_status_payload` (прежний набор полей payload), `_redact_checkpoint` + `sanitize_status_payload` (рекурсивная маскировка значений и ключей checkpoint, правило `restorable=False` при изменении содержимого), `write_status_files` (сериализация один раз, атомарная запись tmp→replace в основной и зеркальный файлы). `values_checkpoint()` остался в контексте (ScopedValues). payload строится только внутри `with self._status_lock` в `write_status`.
- `cdt/pipeline/rollback.py`: `snapshot_name` (бывший `_snapshot_name`), `capture_file_snapshot` (resolve, проверка существования с прежним сообщением, чтение байт), `persist_snapshot` (бывший `_persist_snapshot`, best-effort с проглатыванием OSError), `restore_snapshots` (запись байт, очистка реестра), `close_rollback_boundary` (флаг на контексте — единственный источник состояния). Реестр `_rollback_snapshots` остался полем контекста, копия в памяти авторитетна.
- Границы: вспомогательные модули импортируют контекст только под `TYPE_CHECKING` и не импортируют runner/executor/CLI (проверено AST-скриптом; архитектурные pytest-проверки запланированы задачей 7). `PipelineContext` сохранил все поля, сигнатуры, сообщения об ошибках и identity `cdt.sdk.PipelineContext is cdt.pipeline.context.PipelineContext` (тест реестра). Вторых копий artifacts/timing/rollback/checkpoint нет.
- Тесты: точки подмены часов `cdt.pipeline.context._monotonic` → `cdt.pipeline.timing._monotonic` в `test_pipeline_executor.py` (5 мест); в `test_pipeline_context.py` добавлены `test_plugin_field_mutations_are_reflected_in_status_and_rollback` (прямые мутации полей → payload статуса и rollback, включая best-effort snapshot в `<run_dir>/snapshots` — путь ранее не покрыт) и `test_register_rollback_file_rejects_missing_file`. `test_pipeline_resume.py`, `test_pipeline_status_file.py`, `test_runner.py`, `test_steps_release.py` изменений не потребовали (публичный контракт и monkeypatch-цели runner не переезжали).
- Валидация: `ruff check .` и `ruff format --check` — проходят; `pytest tests/test_pipeline_context.py tests/test_pipeline_executor.py tests/test_pipeline_error_ux.py` — 79 passed; `pytest tests/test_pipeline_resume.py tests/test_pipeline_status_file.py tests/test_runner.py` — 75 passed; `pytest tests/test_pipeline_config.py tests/test_pipeline_registry.py tests/test_pipeline_plan.py` — 165 passed; `pytest tests/test_examples.py tests/test_steps_release.py tests/test_redaction.py tests/test_orca_status.py` — 67 passed; полный `pytest` — 1465 passed, 1 failed (`tests/test_retention.py::test_cli_prune_confirm_updates_latest_marker_and_resolve_run`). Отказ воспроизведён на коммите до задачи `5c0aaab` с изменениями задачи в стеше — тот же известный пре-существующий сбой (совпадение суффиксов run id в одну секунду), вне изменённых областей; регрессии от этой задачи нет.

### Task 5: Отделить логирование и жизненный цикл обычного запуска

**Files:**
- Modify: `cdt/runs.py`
- Create: `cdt/run_output.py`
- Modify: `cdt/pipeline/runner.py`
- Create: `cdt/pipeline/lifecycle.py`
- Modify: `tests/test_run_record_regressions.py`
- Modify: `tests/test_pipeline_status_file.py`
- Modify: `tests/test_runner.py`
- Modify: `tests/test_redaction.py`
- Modify: `tests/test_retention.py`

- [x] Перенести `_TeeStream` и `RunOutputRecorder` в `run_output.py`; оставить совместимый импорт `RunOutputRecorder` из `cdt.runs`.
- [x] Сохранить потоковую маскировку, thread-safe запись, восстановление stdout/stderr, идемпотентное закрытие и существующую best-effort обработку ошибок обычного логирования.
- [x] Выделить в `lifecycle.py` создание/повторное использование run record и владение ресурсами обычного запуска: PID, lifecycle lock, recorder, exit code и последующий auto-prune.
- [x] Оставить в `pipeline/runner.py` последовательную координацию подготовки, lifecycle, создания контекста, resume, executor и rollback. Вынесенный lifecycle не должен импортировать runner.
- [x] Сохранить различия `record_run=False`, direct, detached child и capture child: дочерние режимы не получают ресурсы владельца и не запускают повторную очистку истории.
- [x] Проверить порядок завершения: финальные status/exit/log до освобождения принадлежащих владельцу ресурсов и запуска retention; не заменять исходную ошибку шага ошибкой очистки.
- [x] Обновить тестовые spies и monkeypatch по месту новой реализации, сохранив проверки фактического владения и поведения, а не только вызовов вспомогательных функций.

### Execution Notes

Задача 5 выполнена.

- `cdt/run_output.py`: `_TeeStream` и `RunOutputRecorder` перенесены дословно (потоковая маскировка через `StreamingRedactor`, `threading.Lock`-сериализация записей, восстановление stdout/stderr в `close`, идемпотентное закрытие, проглатывание ошибок логирования). `cdt.runs` реэкспортирует `RunOutputRecorder` (форма `import X as X`) — прежний путь импорта работает; `RunOutputRecorder.__module__` теперь `"cdt.run_output"`, что отражено в тесте контракта (тождество `cdt.runs.RunOutputRecorder is cdt.run_output.RunOutputRecorder` + поведенческие проверки без изменений).
- `cdt/pipeline/lifecycle.py`: `prepare_run_record()` (создание/повторное использование записи: `ensure_run` либо reuse записи capture-ребёнка с прежним сообщением `typer.BadParameter`; `record_run=False` → `None`), `finalize_exit_code()` (exit code пишут direct-владелец и detached-ребёнок, но не capture-ребёнок), `RunOwnership` (PID, lifecycle lock под project lock, установленный recorder) с `record_log_line()` и `release()` — строгий порядок: закрытие recorder (лог финален, терминальные потоки восстановлены) → освобождение lifecycle lock → ровно один `auto_prune_after_run`; каждый шаг best-effort. `acquire_ownership()` возвращает `None` для detached/capture-детей и незаписанных запусков — дочерние режимы не получают ресурсов владельца и не запускают очистку истории.
- `pipeline/runner.py` остался координатором: подготовка → lifecycle (запись, владение) → контекст → resume → executor → rollback; вложенный try/except/else/finally сведён к одному оператору с теми же гарантиями (статус/exit/лог финальны до освобождения ресурсов; исходная ошибка шага не заменяется ошибкой очистки — все шаги `release()` не повышают исключения). Lifecycle не импортирует runner (AST-проверка); `run_output.py` не импортирует pipeline/CLI/runs.
- Тесты: monkeypatch-цели `release_run_lock`/`acquire_run_lock`/`ensure_run` переехали из `cdt.pipeline.runner` в `cdt.pipeline.lifecycle` (новое место определения); проверки фактического владения сохранены (удержание lock во время retention-прохода, отсутствие lock у detached/capture-детей, отсутствие записей при `record_run=False`). `test_redaction.py` импортирует recorder с нового места (`cdt.run_output`); старый путь проверяется в `test_run_record_regressions.py`. Добавлен `test_direct_run_finalizes_status_exit_and_log_before_releasing_owner_resources`: при падающем шаге финальные failed-статус, `exit-code=1` и терминальная строка лога уже на диске в момент освобождения lifecycle lock, исходная `PipelineExecutionError` доходит до вызывающего, после release запись свободна для нового владельца; по конвенции проекта шаг поднимает `typer.BadParameter`, тестовые `cdt_steps*`-модули удаляются из `sys.modules`). `tests/test_pipeline_status_file.py` и `tests/test_retention.py` изменений не потребовали (нет monkeypatch переезжавших внутренних имён; CLI-уровень проверок сохранён).
- Валидация: `ruff check .` — проходит; форматирование изменённых файлов — проходит (`ruff format --check` на всём репозитории падает на 33 пред-существующих файла при ruff 0.17.1, включая нетронутые задачей; воспроизведено и вне этой задачи). `pytest tests/test_run_record_regressions.py tests/test_runner.py tests/test_pipeline_status_file.py` — 58 passed; `pytest tests/test_run_record_regressions.py tests/test_foreground_run.py tests/test_agent_release.py tests/test_retention.py` — 123 passed, 1 failed; `pytest tests/test_pipeline_resume.py tests/test_pipeline_config.py tests/test_pipeline_registry.py tests/test_pipeline_plan.py` — 195 passed; `pytest tests/test_redaction.py tests/test_pipeline_context.py tests/test_pipeline_executor.py tests/test_pipeline_error_ux.py` — 95 passed; `pytest tests/test_examples.py tests/test_steps_release.py tests/test_orca_status.py` — 51 passed; полный `pytest` — 1466 passed, 1 failed. Единственный отказ — `tests/test_retention.py::test_cli_prune_confirm_updates_latest_marker_and_resolve_run`: тот же известный пре-существующий сбой (совпадение суффиксов run id в одну секунду), воспроизведён на чистом базовом коммите `8d0e290` в отдельном worktree с идентичной диагностикой, вне изменённых областей.

### Task 6: Вынести capture-оркестрацию из CLI

**Files:**
- Modify: `cdt/cli_commands/run.py`
- Create: `cdt/capture_run.py`
- Modify: `tests/test_foreground_run.py`
- Modify: `tests/test_run_record_regressions.py`
- Modify: `tests/test_orca_status.py`
- Modify: `tests/test_retention.py`
- Modify: `tests/test_cli.py`

- [x] Перенести создание capture-записи, сборку manifest/child argv, запуск `run_captured_child` и финализацию captured-run в `capture_run.py`.
- [x] Оставить в CLI parsing, проверку сочетаний флагов, production confirmation, пользовательское представление результата и Orca notifications.
- [x] Передавать в оркестратор явные уже проверенные параметры; возвращать результат с run id, exit code и диагностикой, не выбрасывая из него `typer.Exit`.
- [x] Сохранить текущие сообщения и порядок пользовательских уведомлений, `CDT_UI=verbose` только в окружении ребёнка, зеркальный status и сохранение checkpoints/artifacts при ошибке capture.
- [x] Сохранить правило: неполный capture не считается успешным; отсутствие terminal status не превращается в успех при нулевом process exit code.
- [x] Не объединять capture-supervisor и detached worker в общий новый runtime: сохранить самостоятельные контракты `cdt/foreground_run.py` и `cdt/agent_release_worker.py`.
- [x] Проверить ровно одну запись запуска, одного владельца блокировки и один вызов auto-prune, включая ошибки старта и прерывание.

### Execution Notes

Задача 6 выполнена.

- `cdt/capture_run.py`: `run_captured_pipeline()` (создание capture-записи через `create_run`, PID-файл супервизора, lifecycle lock под project lock, сборка manifest-команды и child argv через перенесённые `_capture_manifest_command`/`_capture_child_args`/`_capture_flags`, запуск ребёнка `run_captured_child(build_child_command(...))` с `CDT_UI=verbose` только в окружении ребёнка) и `_finalize_captured_run`/`_terminal_exit_code` перенесены дословно; в `finally` — освобождение lifecycle lock, ровно один auto-prune. Новый frozen dataclass `CapturedRunOutcome` (run id, exit code, error, warning) и `_CAPTURE_CHILD_FLAG`/`_TERMINAL_RUN_STATUSES` живут в `capture_run.py`; `typer.Exit` из оркестратора не поднимается. `capture_run.py` не импортирует CLI и pipeline (проверено AST-скриптом; постоянная архитектурная проверка — задача 7).
- `cdt/cli_commands/run.py`: остались parsing, `_validate_capture_flags`, проверки inputs и production confirmation (включая captured-специфичное правило о недопустимости промптов), preflight `require_posix_capture()` (оставлен в CLI, чтобы сбой платформы по-прежнему не создавал записи и не эмитил Orca-события; monkeypatch-цель `cdt.cli_commands.run.require_posix_capture` в `test_cli.py` не переехала), Orca notifications (`working` → `done`), и пользовательское представление: `Error: …` → `Warning: …` → `Run: …` → Orca `done` — прежний порядок сохранён, включая `Run:` до Orca `done` и «Run: » ровно один раз.
- Сохранены без изменения: правило «неполный capture — не успех» (capture_problems дают exit code 1 и понижают child-success), «нет terminal status — не успех при нулевом exit code», зеркальный status-файл, сохранение checkpoints/artifacts/completed_steps при ошибке capture, 128+signal-код через `_terminal_exit_code`.
- Контракты `cdt/foreground_run.py` и `cdt/agent_release_worker.py` не менялись и не объединялись; `agent_release_worker` не импортирует capture-модули.
- Тесты: в `test_foreground_run.py` spy `release_run_lock` переведён на новое место определения `cdt.capture_run` (бывший `cdt.cli_commands.run`); в `test_cli.py` три импорта `_finalize_captured_run` переведены на `cdt.capture_run`; добавлен `test_capture_startup_failure_finalizes_one_record_and_prunes_once` (ошибка старта ребёнка после создания записи: ровно одна финализированная failed-запись, exit code 1, свободный lifecycle lock, ровно один auto-prune с `exclude_run_id`). `test_orca_status.py`, `test_retention.py` и `test_run_record_regressions.py` изменений не потребовали: Orca-события остались в CLI, `spy_auto_prune` патчит `retention.run_auto_prune` независимо от места вызова, capture-child тесты идут через runner, а не CLI-internals. Прерывание покрывают существующие проверки: `test_capture_cancellation_lets_child_clean_up_then_exits`, `test_capture_escalates_to_kill_when_child_ignores_signals` (уровень foreground_run) и `test_capture_output_restores_terminal_signal_handlers` (CLI-уровень).
- Валидация: `ruff check .` — проходит; `pytest tests/test_foreground_run.py` — 25 passed; `pytest tests/test_cli.py tests/test_orca_status.py` — 53 passed; `pytest tests/test_run_record_regressions.py tests/test_agent_release.py tests/test_retention.py` — 99 passed, 1 failed; `pytest tests/test_examples.py tests/test_steps_release.py tests/test_redaction.py` — без изменений; полный `pytest` — 1467 passed, 1 failed. Единственный отказ — `tests/test_retention.py::test_cli_prune_confirm_updates_latest_marker_and_resolve_run`: известный пре-существующий сбой (совпадение суффиксов run id в одну секунду), воспроизведён с тем же стеком на чистом pre-task HEAD `ca90093` (`git stash` + повторный прогон), вне изменённых областей; регрессии от этой задачи нет.

### Task 7: Закрепить границы модулей и документировать архитектуру

**Files:**
- Create: `tests/test_architecture.py`
- Create: `docs/architecture.md`
- Modify: `docs/plugins.md`
- Modify: `docs/runs.md`
- Modify: `CONTRIBUTING.md`

- [x] Добавить небольшие pytest-проверки импортов через стандартный `ast`, без новой зависимости: статические модели/условия не импортируют runtime/CLI, вспомогательные модули контекста не импортируют orchestrator, executor не импортирует config, capture-оркестратор не импортирует CLI.
- [x] Проверять и локальные импорты; различать type-only зависимости и runtime-зависимости. Ограничить правила конкретными установленными границами, не вводить универсальный архитектурный анализатор.
- [x] Документировать ответственность модулей, направление зависимостей, совместимые фасады и правила размещения новой логики.
- [x] Описать единственный источник состояния в `PipelineContext`, общий lock и владение ресурсами direct/capture/detached.
- [x] Уточнить, что поддерживаемый вход для плагинов — `cdt.sdk`, прежняя установка и формат `plugins:` не меняются, новые внутренние модули не расширяют публичный SDK.
- [x] Выполнить итоговую автоматизированную проверку и сборку единственного Python-пакета; убедиться, что новые модули попадают в дистрибутив.

### Execution Notes

Задача 7 выполнена.

- `tests/test_architecture.py`: анализ только стандартным `ast`, без новых зависимостей. Относительные импорты резолвятся в абсолютные имена `cdt.*` (`from .context import X` → `cdt.pipeline.context`); импорты под `if TYPE_CHECKING:` (обе формы — `TYPE_CHECKING` и `typing.TYPE_CHECKING`) отделяются от runtime-импортов; для `from x import y` фиксируются и база, и `x.y`, чтобы импорт подмодуля не прошёл мимо границы. Мета-тест классификатора проверяет различение runtime/type-only на синтетическом фрагменте.
- Правила закреплены только на установленных задачами 2–6 границах (не универсальный анализатор): статические `specs`/`conditions`/`policy` не импортируют runtime/CLI (включая type-only); помощники контекста `status`/`rollback`/`timing` не импортируют orchestrator, а `context` у них только type-only; `executor` не импортирует `config`; `capture_run` не импортирует CLI и `cdt.pipeline.*`; `run_output` не импортирует pipeline/CLI/`runs`; `lifecycle` не импортирует `runner` (обещания из Execution Notes задач 5–6 стали постоянными проверками). Всего 11 тестов.
- `docs/architecture.md` (новый): направление зависимостей, карта модулей по областям (статическое описание → configured-исполнение → подготовка/resume → состояние → записи/логи/lifecycle → оркестрация/точки входа), совместимые фасады (`cdt.sdk`, `cdt.pipeline`, `cdt.runs.RunOutputRecorder`, реэкспорты `config`, `_restore_resume_status`), правила размещения новой логики, единственный источник состояния в `PipelineContext` с общим `RLock`, владение ресурсами direct/capture/detached (порядок release, отсутствие ресурсов у детей, ровно один auto-prune) и стабильность `cdt.sdk` как входа плагинов.
- `docs/plugins.md`: раздел «Stable plugin surface» — поддерживаемый вход плагинов только `cdt.sdk`, установка и формат `plugins:` не меняются, внутренние модули не расширяют публичный SDK. `docs/runs.md`: после таблицы режимов — правило ровно одного владельца записи и ссылки на architecture.md. `CONTRIBUTING.md`: раздел Architecture с указанием на docs/architecture.md и `pytest tests/test_architecture.py`.
- Валидация: `ruff check .` — проходит; `ruff format --check tests/test_architecture.py` — проходит; `pytest tests/test_architecture.py` — 11 passed; полный `pytest` — 1478 passed, 1 failed (`tests/test_retention.py::test_cli_prune_confirm_updates_latest_marker_and_resolve_run`). Отказ — известный пре-существующий сбой (совпадение суффиксов run id в одну секунду): воспроизведён на чистом pre-task HEAD `672b872` до каких-либо изменений этой задачи с идентичной диагностикой; задача 7 не меняет ни одного файла под `cdt/`, поэтому регрессия исключена. `python -m build` — собраны единственные `cdt_release-0.11.1.tar.gz` и wheel; в wheel присутствуют все новые модули (`specs`, `conditions`, `configured`, `preparation`, `resume`, `status`, `rollback`, `timing`, `lifecycle`, `run_output`, `capture_run`), посторонних top-level пакетов нет — дистрибутив остаётся одним `cdt-release`.

## Проверка

После каждой задачи — `ruff check .` и применимые существующие pytest-наборы для изменённых областей. Тестовые точки подмены разрешено переносить; ослаблять проверяемые гарантии нельзя.

Основные команды:

```bash
pytest tests/test_pipeline_config.py tests/test_pipeline_registry.py tests/test_pipeline_plan.py
pytest tests/test_pipeline_context.py tests/test_pipeline_executor.py tests/test_pipeline_error_ux.py
pytest tests/test_pipeline_resume.py tests/test_pipeline_status_file.py tests/test_runner.py
pytest tests/test_run_record_regressions.py tests/test_foreground_run.py tests/test_agent_release.py tests/test_retention.py
pytest tests/test_examples.py tests/test_steps_release.py tests/test_redaction.py tests/test_orca_status.py
```

Итог:

```bash
ruff check .
pytest
python -m build
```

Автоматизированные сценарии приёмки:

- Старый пользовательский Python-плагин импортируется через SDK, изменяет контекст, регистрирует artifact и работает без изменений.
- Планирование не исполняет шаги; YAML, inputs, условия, retries и timeout capabilities сохраняют прежнюю семантику.
- Resume не повторяет завершённые побочные эффекты и сохраняет действующие отказы для несовместимого состояния.
- Последовательные и параллельные запуски сохраняют согласованные checkpoints, включая частичное завершение ветвей.
- Ошибки, cancellation и rollback сохраняют прежние итоговые состояния; после закрытия release rollback boundary файлы не восстанавливаются.
- Секреты не появляются в сохранённых логах и статусах, включая границы потоковых chunks и ключи checkpoint.
- Direct, capture и detached сохраняют существующее владение ресурсами, поддержку retention и отсутствие двойных run records.
- CLI и self-update проходят существующие тесты; готовый дистрибутив остаётся одним `cdt-release`.

Сборка подтверждает упаковку, но не поведение исполнения; runtime-гарантии проверяются pytest. Внешние публикации и реальные release pipelines для проверки не запускаются.

## Критерии приёмки

- CDT остаётся одним Python-пакетом с прежним способом установки.
- Статическое описание, исполнение настроенных шагов, подготовка, resume, операции контекста, логирование и lifecycle имеют отдельные реализации без дублирования.
- `PipelineContext`, SDK, пользовательские команды и существующие схемы данных совместимы.
- Новые внутренние модули не образуют обратных зависимостей, запрещённых архитектурными проверками.
- Все применимые проверки и итоговая сборка проходят.
- Документация позволяет определить владельца состояния, ресурса или операции без изучения всей цепочки запуска.
