<!-- ralphex-base: 1d37353f266a7797c657e4c7e41701eb33f091e6 -->

# Качество тестовой системы CDT
<!-- plan-slug: test-system-quality -->

## Goal

Удалить неиспользуемую легаси-оркестрацию, добавить проверку типов всего пакета в CI, закрепить безопасное поведение релизного воркера при отказах и сделать времязависимые unit-тесты детерминированными. Документировать выборочные мутационные проверки без новых инструментов и CI-ступеней.

## Context

- `cdt/flows/` содержит четыре модуля оркестрации и `__init__.py`. Внутри репозитория импорты этого пакета найдены только в его четырёх тестовых модулях. Внешнее использование исключить нельзя.
- `pyproject.toml` содержит dev-зависимости pytest, pytest-cov, Ruff, build и twine, но не mypy. Пакет публикует `py.typed`.
- `.github/workflows/ci.yml` проверяет Python 3.10–3.13 на Linux и macOS, собирает пакет и выполняет smoke-проверку установленного wheel.
- `configured_steps()` в `cdt/pipeline/configured.py` возвращает список из `ConfiguredStep`, `ParallelStepGroup` и `SequentialStepGroup`; контракт `PreparedPipeline.steps` в `cdt/pipeline/preparation.py` уже учитывает этот union.
- Запуск проходит через CLI → `start_release()` → detached-воркер → дочерний `cdt run`. Воркер владеет lifecycle-lock до финализации.
- `acquire_run_lock()` в `cdt/runs.py` возвращает `None`, если запись исчезла или lock занят после ожидания. Сейчас воркер продолжает выполнение и в этом случае.
- Подготовка воркера частично находится вне `try`; в `finally` ошибка `write_exit_code()` препятствует следующему вызову `release_run_lock()`. Инициализация `SecretRedactor.from_env()` продублирована.
- `tests/test_agent_release.py` уже проверяет ошибки `Popen`, отсутствующий terminal status, владение lock, JSON и auto-prune; нужны дополнительные сценарии, а не дублирование.
- `release_status()` вычисляет `stale` для умершего процесса без terminal status; чтение статуса само по себе не финализирует запись на диске.
- В retention-тестах используются как фиксированное `NOW`, так и реальные календарные часы. `build_retention_plan()` принимает `now`, `run_auto_prune()` — `now_value`; остальные пути требуют точечной подмены часов.
- Интеграционные тесты реальных процессов используют настоящие monotonic-таймеры и ожидания. Это допустимо и не должно запрещаться правилом для unit-тестов.

## Scope

- Удаление `cdt/flows` и его тестов с явным уведомлением о несовместимости импортов.
- Mypy для всего `cdt/`, включая тела неаннотированных функций, без обязательного режима `strict`.
- Регрессионные тесты и минимальные исправления отказов agent-release.
- Общие неавтоматические фикстуры часов, исправление календарно-зависимых тестов и узкая AST-проверка гигиены.
- Рецепт ручных выборочных мутационных проверок.

## Out of Scope

- Новая модель оркестрации, изменение схемы run-записей или публичных CLI-команд.
- Автоматическое исправление stale-записей при чтении статуса.
- Полная строгая типизация, проверка типов всего `tests/`, массовое устранение `Any`.
- Реальные релизы, публикации или сетевые вызовы в новых тестах отказов.
- Запрет реального времени в интеграционных тестах процессов.
- Автоматизация мутационного тестирования и новые зависимости для него.
- Целевой процент покрытия: удаление кода меняет знаменатель, но не доказывает улучшение поведения.

## Implementation Steps

### Task 1: Удалить легаси-оркестрацию flows

**Files:**
- Delete: `cdt/flows/__init__.py`
- Delete: `cdt/flows/testing_flow.py`
- Delete: `cdt/flows/ios_flow.py`
- Delete: `cdt/flows/prod_flow.py`
- Delete: `cdt/flows/deploy_flow.py`
- Modify: `docs/pipelines.md` — удалить устаревшее предложение про success-sound легаси-`cdt` flows (обнаружено при перепроверке ссылок)
- Delete: `tests/test_flows_test.py`
- Delete: `tests/test_flows_ios.py`
- Delete: `tests/test_flows_prod.py`
- Delete: `tests/test_flows_deploy.py`
- Modify: `CHANGELOG.md`

- [x] Повторно проверить ссылки на flows в коде, документации и упаковке; исторические планы не переписывать.
- [x] Удалить пакет и исключительно его тесты, сохранив общие сервисы и шаги, используемые pipeline.
- [x] В разделе unreleased явно указать, что недокументированные импорты `cdt.flows.*` больше не поддерживаются.
- [x] Выполнить Ruff, полный pytest и сборку; проверить отсутствие `cdt/flows` в новом wheel и sdist.

### Task 2: Включить mypy для всего пакета

**Files:**
- Modify: `pyproject.toml`
- Modify: `.github/workflows/ci.yml`
- Modify: `tests/test_workflows.py`
- Modify: `CONTRIBUTING.md`
- Modify: файлы `cdt/`, отмеченные первым baseline-прогоном; точный список определяется его диагностикой, включая проверку контрактов `cdt/pipeline/configured.py` и `cdt/pipeline/preparation.py`.

- [x] Добавить совместимую с поддерживаемыми версиями Python dev-зависимость mypy и необходимые сторонние stubs по результатам диагностики.
- [x] Настроить единый запуск `python -m mypy cdt`, `check_untyped_defs` и обнаружение неиспользуемых suppressions; не включать обязательный `strict`.
- [x] Выполнить baseline по всему пакету и исправить ошибки аннотаций, сужения типов и интерфейсов без изменения поведения.
- [x] Не исключать внутренние модули из проверки и не применять глобальные `ignore_errors` или `ignore_missing_imports`. Исключения для действительно нетипизированных внешних библиотек ограничивать их модулями и пояснять.
- [x] Сохранить union шагов и групп во всех соответствующих контрактах; не маскировать несовместимость заменой на `Any`.
- [x] Добавить команду mypy в существующую CI-матрицу Python 3.10–3.13 и Linux/macOS, а также в CONTRIBUTING.
- [x] Дополнить `tests/test_workflows.py` проверкой наличия команды полного typecheck.
- [x] Перед завершением задачи получить зелёные mypy, Ruff и полный pytest; не оставлять промежуточный падающий CI как отдельный завершённый этап.

#### Task 2

- Baseline: 128 ошибок в 23 файлах (mypy 2.4.1, `--check-untyped-defs`). Ключевой контракт: протокол `Step` объявлял `name` как изменяемый атрибут, а группы шагов (`ParallelStepGroup`/`SequentialStepGroup`) — read-only property, поэтому union `ConfiguredStep | ParallelStepGroup | SequentialStepGroup` не удовлетворял `Step`. Исправление: член `name` в протоколе объявлен через `@property` (read-only); присваиваний `step.name` в коде нет. Union сохранён везде, `Any`-маскировки нет.
- В `PipelineContext` добавлено свойство `scoped_values` (после `__post_init__` хранилище всегда `ScopedValues`); публичный контракт `values: ScopedValues | dict[str, str]` сохранён, внутренние обращения переведены на свойство.
- В `cdt/recovery.py` сужение типов выполнено эквивалентными `if not ...: raise _Blocked(...)` с теми же кодами и сообщениями (поведение идентично `_require`), `TypeGuard` для `_strings`/`_mapping`, `cast(list[StepSpec], ...)` после явной проверки отсутствия групп.
- Фазовые инварианты `google_play_state.py`/`appstore_state.py` сужены существующим в проекте паттерном `assert ... is not None` (как в `steps/python.py`); поведение на штатных путях не меняется.
- `cdt/runner.py`: Popen теперь получает `env=` напрямую; `env=None` наследует окружение так же, как опущенный дефолт (тест `tests/test_runner.py::test_run_verbose_uses_popen_without_temp_log` обновлён на `{"env": None}`).
- `cdt/pipeline/lifecycle.py`: добавлен явный `typer.BadParameter` для `capture_child` без `run_id` (ранее в этом невалидном пути падал `TypeError` внутри `run_paths`).
- Stub-зависимости: `types-PyYAML`, `types-httplib2`. Для `googleapiclient.*` и `google_auth_httplib2.*` stubs не существуют — единственное точечное `ignore_missing_imports` через `[[tool.mypy.overrides]]` с комментарием в `pyproject.toml`; глобальных исключений нет, внутренние модули не исключались.
- С mypy 2.4.1 + stubs PyYAML вскрылись два ранее скрытых места в `cdt/pipeline/config.py` (fallback `yaml = None` и ставший неиспользуемым `type: ignore`); исправлены точечно.

### Task 3: Закрепить безопасные отказы релизного воркера

**Files:**
- Modify: `cdt/agent_release_worker.py`
- Modify: `tests/test_agent_release.py`
- Modify: `CHANGELOG.md`

- [x] Добавить регрессии для отказов до запуска дочернего процесса: ошибка подготовки, таймаут project-lock, возвращённый `None` при handover lifecycle-lock и исчезнувшая run-запись.
- [x] При указанном `run_id` запрещать запуск дочернего процесса без полученного lifecycle-lock. Завершаться ненулевым кодом, не перезаписывать файлы чужого владельца, не создавать заново исчезнувшую запись и не запускать auto-prune.
- [x] Сохранить существующий режим без `run_id`; не требовать отсутствующий lifecycle-lock от легаси-вызовов воркера.
- [x] После получения lock обеспечить его освобождение при ошибках подготовки, чтения/записи лога, записи terminal status и exit-файла.
- [x] При ошибке финализации возвращать ненулевой результат; записывать доступную диагностику с редактированием секретов. Не обещать сохранение статуса при недоступном хранилище.
- [x] Вызывать auto-prune только после успешной финализации принадлежащей воркеру записи и освобождения lock, ровно один раз; ошибку финализации не превращать в повод для очистки.
- [x] Удалить повторную инициализацию redactor и закрепить единственный вызов тестом.
- [x] Расширить существующий тест отсутствующего terminal status: дочерние exit-коды `0` и ненулевой, сохранение уже записанных terminal statuses, отсутствие секретов в диагностике.
- [x] Использовать subprocess-фейки и fault injection вместо реальных дочерних запусков, ожиданий и сети.
- [x] Добавить запись об исправленных отказах в CHANGELOG; выполнить тесты agent-release, run-record regressions и retention, mypy и Ruff.

### Task 4: Покрыть status, stop и CLI-контракты agent-release

**Files:**
- Modify: `tests/test_agent_release.py`
- Modify: `cdt/agent_release.py` — только минимальные исправления выявленных регрессий.
- Modify: `cdt/cli_commands/agent_release.py` — только минимальные исправления выявленных регрессий.
- Modify: `CHANGELOG.md` — если меняется наблюдаемое поведение.

- [x] Проверить умерший PID без exit-файла и terminal status: `status` и `wait` возвращают `stale`, не модифицируя запись.
- [x] Проверить неизвестный run, отсутствующий PID, уже умерший процесс и отказ останавливать foreground-run.
- [x] Проверить остановку занятого detached-run через SIGTERM, эскалацию до SIGKILL по таймауту и исчезновение процесса во время отправки сигнала.
- [x] Подменять PID-проверки, сигналы, sleep и monotonic; не посылать реальные сигналы.
- [x] Дополнить JSON-проверки `start/status/stop`: корректный JSON без постороннего stdout, существующие обязательные поля, `stop_result`, редактирование секретов и текущие коды завершения CLI.
- [x] Для `start --json` проверить ошибки конфигурации, неизвестный pipeline, неверные inputs и необходимость production-confirmation без вызова запуска.
- [x] Сохранить разрешение run по `--run`, по последнему запуску pipeline и существующие легаси-пути файлов.
- [x] Выполнить focused pytest для agent-release и CLI, mypy и Ruff.

### Task 5: Сделать времязависимые unit-тесты детерминированными

**Files:**
- Create: `tests/conftest.py`
- Modify: `tests/test_retention.py`
- Modify: `tests/test_agent_release.py`
- Modify: `tests/test_foreground_run.py`
- Modify: `tests/test_run_record_regressions.py`
- Modify: `tests/test_cli.py`
- Modify: `tests/test_services_appstore.py`
- Modify: `CONTRIBUTING.md`

- [x] Добавить небольшие повторно используемые фикстуры фиксированного UTC-времени и управляемых monotonic-часов с продвижением без реального ожидания. Не делать их глобальными autouse.
- [x] Передавать фиксированное время через существующие `now` и `now_value`; в путях без инъекции подменять часы в модуле-потребителе.
- [x] Согласовать часы создания записей, планирования retention и повторной проверки при удалении; не оставлять смесь фиксированных и реальных дат внутри одного сценария.
- [x] Перевести текущие календарные расчёты свежести и возраста на фикстуры, включая CLI и auto-prune.
- [x] Заменить зависимый от текущего времени assertion deadline в `tests/test_services_appstore.py` проверкой с управляемыми часами.
- [x] Использовать общую monotonic-фикстуру в новых тестах wait/stop вместо дублирования локальных реализаций.
- [x] Сохранить реальные monotonic-таймеры и ожидания в интеграционных проверках настоящих процессов.
- [x] Документировать правило: unit-тесты времени используют инъекцию или локальную подмену; календарные ожидания не вычисляются от реальных часов. Привести исправленный retention-тест как пример.
- [x] Проверить одни и те же сценарии retention с фиксированными датами разных лет и около границы суток; результаты должны совпадать при одинаковом относительном возрасте записей.

### Task 6: Закрепить узкое статическое правило гигиены времени

**Files:**
- Modify: `tests/test_architecture.py`
- Modify: `CONTRIBUTING.md`

- [x] Добавить отдельную AST-проверку прямых обращений к календарным часам в Python-файлах `tests/`: `datetime.now`, `datetime.utcnow` и `date.today`, включая обычные импортные алиасы.
- [x] Проверять вызовы во всём тестовом коде, а не только непосредственно внутри assert: иначе реальные даты легко попадут в проверку через переменную или helper.
- [x] Не запрещать произвольные функции с именем `now`, методы фейковых часов, определения методов, комментарии, строки и monotonic-таймеры интеграционных тестов.
- [x] Исправить обнаруженные прямые обращения в рамках предыдущей задачи; правило применять ко всему текущему дереву без Git-diff baseline и обещания «только новые нарушения».
- [x] Добавить положительные и отрицательные примеры для самого анализатора, включая импортные алиасы и фейковые часы; диагностика должна содержать путь и строку.
- [x] Документировать ограничение: это защита от распространённых прямых вызовов, а не полноценный анализ потоков данных.
- [x] Выполнить `pytest -q tests/test_architecture.py`, Ruff и полный pytest.

### Task 7: Описать выборочные мутационные проверки и завершить валидацию

**Files:**
- Modify: `CONTRIBUTING.md`

- [x] Описать рецепт ручной проверки из 3–4 независимых точечных мутаций в изменённых критичных модулях: `cdt/redaction.py`, `cdt/pipeline/policy.py`, `cdt/pipeline/lifecycle.py`, `cdt/recovery.py`, `cdt/runs.py`.
- [x] Для примеров указать соответствующие существующие тестовые наборы: redaction, pipeline execution/resume, recovery и run-record regressions.
- [x] Зафиксировать порядок: зелёный baseline → одна мутация → focused pytest → ожидаемое содержательное падение → точное восстановление → зелёный повторный прогон.
- [x] Указать, что синтаксическая ошибка или ошибка импорта не считается обнаруженной смысловой мутацией; выжившая мутация требует анализа тестового пробела.
- [x] Требовать восстановления только собственной мутации, без сброса чужих изменений. Не добавлять mutmut, CI-ступень или обязательный запуск реального релиза.
- [x] Выполнить итоговые проверки из Validation и отдельно зафиксировать, что изменение общего coverage после удаления flows не является новым покрытием критических сценариев.

#### Task 7

- Раздел «Mutation spot-checks» добавлен в `CONTRIBUTING.md` (после «Time in tests», перед «Architecture»): ручной рецепт 3–4 независимых точечных мутаций за сессию в пяти критичных модулях, без mutmut/CI-ступени/реального релиза; явный порядок baseline → одна мутация → focused pytest → содержательное падение → точное восстановление (только собственной мутации, без сброса дерева) → зелёный повторный прогон; синтаксическая/импортная ошибка не засчитывается как пойманная смысловая мутация (чинить мутацию, не тест), выжившая мутация — тестовый пробел, требующий анализа.
- Пять проработанных примеров с точками мутаций и существующими набором/тестом, который должен упасть: redaction (`len(candidate) >= 4 → > 4` в `from_env`, `tests/test_redaction.py::test_find_secrets_skips_short_values_and_matches_multiline_fragments`), policy (`>= → >` по `max_attempts` в `run_with_retry_policy`, `tests/test_pipeline_executor.py::test_retry_attempts_are_bounded_and_exhaustion_is_terminal`), lifecycle (перестановка `auto_prune_after_run` перед `release_run_lock` в `RunOwnership.release` — pruning при удержанном lifecycle-lock; `tests/test_pipeline_executor.py` + `tests/test_pipeline_resume.py` + `tests/test_retention.py::test_run_modes_trigger_auto_prune_only_for_the_direct_owner`), recovery (удаление `not any(p.is_symlink() ...)` из `_require`-гарда путей в `_diagnose`, `tests/test_recovery.py::test_symlink_record_rejected`), runs (`return "stale" → return "running"` в ветке `ProcessLookupError` в `_effective_status`, `tests/test_run_record_regressions.py`). Все точки выверены по актуальному коду модулей и реально существующим тестам.
- Валидация: `ruff check .` — чисто; `mypy cdt` — 91 файл без ошибок; `pytest tests/test_architecture.py tests/test_workflows.py` — 22 passed; комбинированный `tests/test_agent_release.py + tests/test_run_record_regressions.py + tests/test_retention.py` — 125 passed + 1 предсуществующий комбинированный отказ (`test_direct_run_finalizes_status_exit_and_log_before_releasing_owner_resources`, sys.modules-загрязнение `cdt_steps`, зафиксирован в Task 3/4/5 и воспроизведён на базовом HEAD; задача меняла только markdown — повлиять не могла; standalone: 13 + 39 + 74 passed); `tests/test_cli.py + tests/test_foreground_run.py + tests/test_services_appstore.py` — 128 passed; полный `pytest -q --cov=cdt` — 1520 passed, TOTAL 92% (предсуществующий комбинированный отказ в полном прогоне не проявился); `python -m build` + `twine check dist/*` — PASSED, в свежих wheel и sdist записей `cdt/flows` нет.
- Coverage-наблюдение (сравнение с базовым коммитом `1d37353` через временный worktree, тот же venv): TOTAL 8928→8491 statements, 91%→92%. Сдвиг +1 п.п. — артефакт знаменателя: flows (492 statements, покрыто ~72%) покинули и числитель, и знаменатель; проценты пяти критичных модулей не выросли от удаления (redaction 97%, policy 100%, recovery 98%, runs 96% — без изменений; lifecycle 98%→95% — модуль вырос с 42 до 44 statements за счёт кода укрепления отказов из Task 3, а не от покрытия). Новое покрытие критических сценариев дают добавленные в Task 3–5 регрессии, а не удаление flows; целевой процент покрытия по-прежнему не вводится.

## Validation

Автоматические проверки из активного dev-окружения:

```bash
python -m ruff check .
python -m mypy cdt
python -m pytest -q tests/test_architecture.py tests/test_workflows.py
python -m pytest -q tests/test_agent_release.py tests/test_run_record_regressions.py tests/test_retention.py
python -m pytest -q tests/test_cli.py tests/test_foreground_run.py tests/test_services_appstore.py
python -m pytest -q --cov=cdt --cov-report=term
python -m build
python -m twine check dist/*
```

Mypy применяется после завершения Task 2. Сборку и проверку артефактов выполнять на актуальных результатах сборки, не на старом содержимом `dist/`.

Существующая CI-матрица должна оставаться зелёной на Python 3.10–3.13, Linux и macOS, включая smoke-проверку установленного wheel.

Наблюдаемые сценарии:

- Недоступный lifecycle-lock не приводит к запуску дочернего процесса или изменению чужой run-записи.
- Ошибка финализации не пропускает освобождение полученного lock и не вызывает auto-prune.
- Нулевой exit дочернего процесса без terminal status не считается успешным релизом.
- `stale` обнаруживается без побочной записи состояния.
- Stop корректно обрабатывает исчезновение процесса и эскалацию сигнала с фейковыми часами.
- JSON остаётся машинно-читаемым и не раскрывает секреты.
- Retention принимает одинаковые решения при одинаковом относительном возрасте записей независимо от календарной даты.
- Новые проверки отказов не запускают реальные процессы и не используют сеть.

Проверка состава wheel/sdist выполняется отдельно: удалённого пакета flows в них нет. Мутационный рецепт остаётся ручным инструментом; его выполнение не подменяется зелёным typecheck или pytest.

## Acceptance Criteria

- `cdt/flows` и его четыре тестовых модуля удалены; несовместимость импортов явно отражена в CHANGELOG.
- `python -m mypy cdt` проверяет весь пакет, включая тела неаннотированных функций, и выполняется в CI без исключения внутренних модулей.
- Воркер не запускает pipeline без обязательного lifecycle-lock и освобождает полученный lock при проверенных отказах финализации.
- Критичные ветви worker/status/stop и JSON-контракты закреплены автоматическими регрессиями.
- Календарные unit-тесты детерминированы; AST-проверка запрещает новые прямые обращения к реальным календарным часам.
- Интеграционные таймеры процессов и существующая CLI-совместимость сохранены.
- CONTRIBUTING содержит команды typecheck, правила работы со временем и безопасный рецепт мутационной проверки.
- Полный pytest, Ruff, mypy, сборка, проверка метаданных и существующая CI-матрица проходят.

## Execution Notes

### Task 1

- Перепроверка ссылок: `cdt.flows` импортируется только внутри пакета и его четырёх тестовых модулей; CLI, pipeline, steps, services, архитектурные тесты, CI-workflows и упаковка (`include = ["cdt*"]`) ссылок не содержат. Все четыре модуля flows только потребляют общие сервисы/шаги и ничего не определяют для pipeline.
- Обнаружена устаревшая ссылка в документации: предложение в `docs/pipelines.md` (раздел Terminal sounds) о success-sound легаси-`cdt` flows стало неверным после удаления пакета. Внесено минимальное точечное удаление одного предложения в `docs/pipelines.md` (малое, необходимое, обратимое изменение в рамках Scope удаления flows); файл добавлен в список файлов этой задачи.

### Task 3

- Handover-гейт перенесён до любых записей и mkdir: при `--run-id` воркер завершается с кодом 1 (сообщение в stderr) без запуска дочернего процесса, без записи в чужую запись, без воссоздания исчезнувшей записи и без auto-prune в четырёх случаях отказа — невалидный run id, исчезнувшая run-запись, `Timeout` project-lock (fault injection), `None` от `acquire_run_lock` (реальная блокировка владельцем, `RUN_LOCK_HANDOVER_TIMEOUT=0`). Легаси-режим без `--run-id` не изменился: lock не требуется, auto-prune не планируется.
- Подготовка (единственная инициализация redactor, mkdir) перенесена внутрь `try` после захвата lock; `write_exit_code` в `finally` защищён, поэтому полученный lifecycle-lock освобождается при любой ошибке подготовки, лога, terminal status или exit-файла. Ошибка финализации даёт ненулевой результат и redacted-диагностику (fallback в stderr, если хранилище недоступно); auto-prune вызывается ровно один раз и только при `lifecycle is not None and finalized`.
- Тесты: восемь новых/расширенных регрессий в `tests/test_agent_release.py` на subprocess-фейках и fault injection (`_BusyProjectLock`, сломанные `_load_project_env`/`write_json_atomic`, spy на `run_auto_prune` и `SecretRedactor.from_env`); существующий тест отсутствующего terminal status параметризован по exit-кодам 0/7 с проверкой redaction и дополнен тестом сохранения уже записанного terminal status; он же переключён на реальную run-запись, поскольку run-id-режим теперь требует существующую запись.
- Предсуществующий отказ вне задачи: `tests/test_run_record_regressions.py::test_direct_run_finalizes_status_exit_and_log_before_releasing_owner_resources` падает в комбинированном прогоне и на базовом HEAD (проверка через `git stash`: те же 1 failed/99 passed из-за `sys.modules`-загрязнения `cdt_steps` между двумя предсуществующими тестами). Задача не добавила и не ухудшила его: с изменениями 108 passed + тот же единственный отказ. Гигиена модулей — предмет последующих задач плана, здесь не чинился.
- Валидация: `ruff check .`, `mypy cdt` (91 файл), комбинированный focused pytest agent-release/run-record/retention, а также полный `tests/test_agent_first.py` (61 passed) как non-regression для реальных subprocess-вызовов воркера с `--run-id` по mkdir-only директориям записи.

### Task 4

- Все запланированные сценарии воспроизведены на текущей реализации без единого расхождения: `stale` для умершего PID без exit-файла и terminal status возвращается и `status`, и `wait` без ожиданий и без записи в диск; stop отклоняет неизвестный run, отсутствующий PID, уже умерший процесс и foreground-run (`not_detached`); SIGTERM завершает занятой detached-run, таймаут эскалирует до SIGKILL, `ProcessLookupError` при SIGTERM даёт `not_running` без изменений записи, при SIGKILL — `killed` с финализацией `cancelled`; JSON-контракты `start/status/stop` и коды выхода 0/1/2 подтверждены; разрешение по `--run`, по последнему запуску pipeline и легаси-пути `agent-release-<pipeline>.*` сохранены. Минимальных исправлений в `cdt/agent_release.py` и `cdt/cli_commands/agent_release.py` не потребовалось, наблюдаемое поведение не изменилось — CHANGELOG не тронут.
- 13 новых/расширенных тестов в `tests/test_agent_release.py`; PID-проверки, `os.killpg`, `time.sleep` и `time.monotonic` везде подменены — реальных сигналов и реальных ожиданий нет.
- Валидация: `pytest tests/test_agent_release.py` — 39 passed; `pytest tests/test_cli.py tests/test_foreground_run.py tests/test_run_record_regressions.py` — 84 passed; `pytest tests/test_cli.py tests/test_foreground_run.py tests/test_services_appstore.py` — 128 passed; `ruff check .` и `mypy cdt` (91 файл) — чисто.
- Предсуществующий комбинированный отказ `tests/test_run_record_regressions.py::test_direct_run_finalizes_status_exit_and_log_before_releasing_owner_resources` (sys.modules-загрязнение `cdt_steps`) воспроизведён на базовом HEAD через `git stash` с тем же исходом (1 failed в комбинированных прогонах, файл проходит standalone): задача не добавила и не ухудшила его; отдельно `test_run_record_regressions.py` — 13 passed, `test_agent_release.py` — 39 passed.

### Task 5

- Общие фикстуры в новом `tests/conftest.py`, все opt-in (не autouse): константа `FIXED_NOW` (2026-10-22 12:00 UTC) и фикстура `fixed_now`; `ManagedMonotonicClock`/`managed_clock` с `advance()` без реального ожидания; `freeze_datetime(monkeypatch)` — фабрика, подменяющая `datetime` в модуле-потребителе подклассом с фиксированным `now` (наследует `fromisoformat`/`timedelta`/`astimezone`).
- Инъекция через существующие параметры: планы строятся с `now=FIXED_NOW`/`now=NOW`, spy-сценарии в regression/agent-release/foreground тестах переведены с `datetime.now(timezone.utc)` на `FIXED_NOW`. Потребители без инъекции подменяются в их модуле: `cdt.retention` (планирование `run_auto_prune` по умолчанию и повторная проверка перед удалением в `execute_retention`) — 18 точек; `cdt.runs` (создание записей и `generate_run_id`) — в 9 сценариях, где записи создаются реальными прогонами pipeline; `cdt.cli_commands.history` (CLI `history prune`) — в 7 сценариях.
- Часы согласованы: в каждом сценарии с фиксированными датами записей фиксированы также планирование и recheck; помощник `execute_plan` в `tests/test_retention.py` замораживает `retention`-часы для всех прямых прогонов plan+execute; сценарий без фиксированных дат (`test_run_modes_trigger_auto_prune_only_for_the_direct_owner`) оставлен полностью на реальных часах — смесь не создана.
- CLI и auto-prune: `_make_finished_run`/`seed_old_runs`/`_seed_old_success` используют `FIXED_NOW`-возрасты; автопрун-тесты и CLI-prune-тесты работают на фиксированном моменте. Calendars устранены: `grep datetime.now tests/{test_retention,test_agent_release,test_foreground_run,test_run_record_regressions,test_cli,test_services_appstore}.py` — пусто.
- Appstore: зависимый от реальных часов assertion `seen["deadline"] - appstore.time.time() <= 5` заменён управляемыми часами (`appstore.time.time → lambda: 1000.0`), проверяется точный `deadline == 1005.0`.
- Wait/stop: локальные `clock = {"value": ...}` реализации в двух stop-тестах заменены общей фикстурой `managed_clock` (обёртки `ticking_monotonic`/`jumping_monotonic` поверх неё); поведение зонда часов сохранено (первый зонда задаёт deadline, следующие — за пределами grace).
- Интеграционные таймеры сохранены: реальные `time.monotonic`/`time.time` и ожидания в `tests/test_foreground_run.py`, `tests/test_agent_first.py`, `tests/test_runner.py` не менялись (проверено diff).
- Новый параметризованный тест `test_retention_decisions_are_independent_of_the_calendar_date` (4 фиксированные даты: високосный февраль у границы суток, сразу после полуночи, граница года, общий FIXED_NOW) доказывает одинаковые решения при одинаковом относительном возрасте записей.
- CONTRIBUTING: добавлен раздел «Time in tests» с правилом (инъекция или подмена в модуле-потребителе, календарные ожидания не от реальных часов), описанием фикстур, примером исправленного retention-теста и исключением для интеграционных тестов реальных процессов.
- Валидация: `ruff check .` — чисто; `mypy cdt` — 91 файл без ошибок; `pytest tests/test_architecture.py tests/test_workflows.py` — 17 passed; `pytest tests/test_agent_release.py tests/test_run_record_regressions.py tests/test_retention.py` — 125 passed + 1 предсуществующий комбинированный отказ (sys.modules-загрязнение `cdt_steps`, воспроизведён до изменений на этих же файлах: тот же единственный отказ, standalone-файл — 13 passed); `pytest tests/test_cli.py tests/test_foreground_run.py tests/test_services_appstore.py` — 128 passed; полный `pytest -q --cov=cdt` — 1515 passed. `python -m build`/`twine check` к тестово-документационной задаче неприменимы (состав wheel/sdist не меняется: тесты и CONTRIBUTING не упаковываются); финальная сборка останется за итоговой валидацией плана (Task 7).

### Task 6

- Правило реализовано в `tests/test_architecture.py` отдельным AST-обходчиком `_CalendarClockCallFinder` с стеком областей: разрешаются импортные алиасы (`import datetime`/`import datetime as dtm` → `datetime.now`/`datetime.utcnow`/`date.today`; `from datetime import datetime/date` с алиасами → `.now`/`.utcnow`/`.today`); локальное переприсваивание имени затеняет настоящий импорт, поэтому фейковые часы не помечаются.
- Обходчик проверяет все `ast.Call` файла, а не только вызовы внутри assert. Разрешены и покрыты отрицательными примерами: произвольные функции с именем `now` (голый вызов), методы фейковых часов (`FrozenDatetime.now`, `Clock().today`, подменённый модуль потребителя), определения методов (`def now(...)` в `tests/test_steps_python.py` и conftest), комментарии и строки (docstring в `tests/conftest.py`), monotonic-таймеры интеграционных тестов; также не помечаются конструктор `datetime(...)`, прочие classmethods (`strptime`, `fromisoformat`) и обращения без вызова (`datetime.timezone.utc`).
- Проверка дерева: `test_tests_do_not_read_the_real_calendar_clock` сканирует все `*.py` в `tests/` (включая conftest и helpers) по всему текущему дереву, без Git-diff baseline; прямых обращений не осталось — исправления выполнены в Task 5, в этой задаче чинить было нечего.
- Самопроверки анализатора: положительные примеры для module-алиасов (`import datetime as dtm`) и class-алиасов (`from datetime import datetime as dt`), отрицательный пример с фейковыми часами/хелперами/строками/комментариями и тест формата диагностики `path:line: call()`.
- Замечание по реализации: при смешивании `import datetime` и `from datetime import datetime` в одном модуле последнее связывание выигрывает (как в runtime-семантике Python), поэтому положительные примеры module- и class-алиасов разнесены по двум файлам.
- CONTRIBUTING: в раздел «Time in tests» добавлено описание статической проверки (алиасы, весь тестовый код, диагностика `path:line`, разрешённые случаи) и ограничение — защита от распространённых прямых вызовов, а не анализ потоков данных (`time.time()`-арифметика и косвенные чтения не отслеживаются); раздел Architecture дополнен упоминанием новой проверки.
- Валидация: `pytest -q tests/test_architecture.py` — 16 passed (+5 новых тестов); `ruff check .` — чисто; полный `pytest -q` — 1520 passed, без отказов (предсуществующий комбинированный отказ из Task 3/5 в полном прогоне не проявился, как и в Task 5).

