<p align="center">
  <img src="assets/banner.svg" alt="agent-harness-kit — запреты в коде, а не в промпте" width="100%">
</p>

<h1 align="center">agent-harness-kit</h1>

<p align="center">
  <strong>Ограничения для автономных агентов разработки.</strong><br>
  Запреты живут в коде, а не в промпте.
</p>

<p align="center">
  <a href="https://github.com/necroz/agent-harness-kit/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/necroz/agent-harness-kit/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue">
  <img alt="Лицензия: MIT" src="https://img.shields.io/badge/license-MIT-green">
  <img alt="Зависимостей нет" src="https://img.shields.io/badge/dependencies-0-brightgreen">
</p>

<p align="center">
  <a href="README.md">English version</a> ·
  <a href="docs/reference.ru.md">Справочник</a> ·
  <a href="CONTRIBUTING.md">Участие</a> ·
  <a href="SECURITY.md">Безопасность</a>
</p>

## Проблема

Промпт — просьба, а не правило. Агенту можно сказать «никогда не делай push»,
«не трогай хуки» или «не печатай `.env`» — и он всё равно это сделает.

Хуки, git-гейты и ревью стоят вне промпта. Агент не может уговорить их.
`agent-harness-kit` ставит такие правила на путь инструментов четырёх агентов:
**ZCode**, **Claude Code**, **Codex** и **OpenCode**.

Один файл `harness.toml` описывает проект. Кит проверяет его до запуска
инструмента, до попадания коммита и до приёмки карточки.

## Что входит

| Часть | Где работает | Что делает |
|---|---|---|
| **Сторож** | хук агента `PreToolUse` | Отклоняет вызов инструмента до исполнения: обход pre-commit, правку хуков и набора, вывод секретов, запись в прод-БД, подделку вердикта ревью, приёмку своей карточки. Воркеру дополнительно нельзя: push, переписывание истории, stash, `rm -r` вне временных каталогов, правка защищённых файлов, смена расписания, продвижение `main`. |
| **Гейты** | git `pre-commit` | Проверяет секреты на каждом коммите, затем запускает ваши быстрые команды и, только если они зелёные, медленные. Коммит без кода ничего не запускает. |
| **Ревью-гейт** | git `commit-msg` | Коммит с кодом меняет только файлы из карточки и требует approve ревьюера с чистым контекстом на этот staged-дифф. |
| **Цикл** | хук `commit-msg` и CLI | Карточки, `spec.md`, `plan.md`, приёмка владельца, коммиты кода, цепочки зависимых карточек и приёмка цепочки одной командой. |
| **Память воркера** | CLI | Длинные журналы превращаются в индекс и одну запись на файл. |
| **Авто-приёмка** | CLI и таймер | Воркер подаёт заявку. Независимый приёмщик проверяет спеку, план и результат. Кит принимает или отклоняет, затем сливает ветку. |

## Как устроено

```mermaid
flowchart LR
    E["Вызов инструмента"] --> A["Адаптер<br/>ZCode · Claude Code<br/>Codex · OpenCode"]
    A --> G["Движок сторожа"]
    P["harness.toml"] --> G
    G -->|пропуск| T["Инструмент работает"]
    G -->|запрет| D["Причина агенту"]
```

- **Политика** — `harness.toml` в корне проекта. Сторож ищет его вверх от
  каталога события, путей файлов и `cd` в команде. Нет файла — нет защиты.
- **Роль** — `worker`, `owner` или `unknown`. Сторож читает признаки по порядку:
  `HARNESS_ROLE` в окружении, база планировщика ZCode, управляющий терминал в
  цепочке процессов и `[worker].owner_hosts`. При `unknown` правила воркера
  выключены, приёмка закрыта.
- **Ревьюер** — субагент в ZCode и Claude Code или отдельная команда в Codex и
  OpenCode. Модель ревьюера отличается от модели, которая писала код.

## Быстрый старт

```bash
git clone https://github.com/necroz/agent-harness-kit.git ~/Projects/agent-harness-kit

cd ~/Projects/your-project
python3 -I ~/Projects/agent-harness-kit/bin/harness-kit init --agent claude --level light
```

1. Прочитайте вывод. Поправьте `harness.toml`, если нужно.
2. Закоммитьте `harness.toml` и файл инструкций агента. `init` сам не коммитит.
3. Проверьте настройку: `~/.local/bin/harness-kit doctor --agent claude`.

Запускайте `init` из своего терминала. Сторож запрещает эту команду агенту.
Агенты: `claude`, `zcode`, `codex`, `opencode`. Уровень по умолчанию — `standard`.

Постоянная команда в `PATH` — editable-установка. Шаблоны остаются рядом с пакетом:

```bash
python3 -m pip install --user -e ~/Projects/agent-harness-kit
harness-kit doctor --agent claude
```

Киту нужна только стандартная библиотека Python 3.11+.

## Уровни строгости

Ключ `level` в секции `[project]` задаёт потолок. Сторож работает на любом уровне.

| Уровень | Сторож | Гейты | Карточки и ревью | Цикл | Для чего |
|---|---|---|---|---|---|
| `light` | да | нет | нет | нет | прототип, пет-проект |
| `standard` | да | да | нет | нет | проект с линтером и тестами |
| `strict` | да | да | да | да | работа по задачам и автономный воркер |

Часть выше уровня выключена, даже если её секция заполнена. Уровень
поднимается правкой одной строки. Повторный `install` не нужен: хуки стоят на
всех уровнях.

## Цикл разработки

```mermaid
flowchart LR
    C["Карточка"] --> S["spec.md"] --> P["plan.md"]
    S -. приёмка владельца .-> O["Владелец"]
    P -. приёмка владельца .-> O
    P --> B["Код и тесты"]
    B --> R["Ревьюер<br/>чистый контекст"]
    R -->|approve| M["Слияние в main"]
    R -->|fix| B
    R -->|escalate| Q["Блокер для владельца"]
```

1. Напишите карточку в `docs/tasks/backlog.md` (путь задаёт `review.cards_glob`).
2. Воркер выполняет `harness-kit cycle draft TASK-12` и коммитит спеку и план.
3. Вы выполняете `harness-kit cycle approve TASK-12`.
4. Воркер пишет код и тесты, проходит ревью и коммитит.
5. Вы сливаете ветку или принимаете всю цепочку: `harness-kit cycle accept-chain TASK-12`.

Доска владельца:

| Команда | Отвечает |
|---|---|
| `harness-kit cycle queue` | Что ждёт меня? |
| `harness-kit cycle show TASK-12` | Что с этой карточкой? |
| `harness-kit cycle chain TASK-12` | Готова ли цепочка к приёмке? |
| `harness-kit cycle start TASK-12` | Создать ветку и рабочее дерево карточки. |
| `harness-kit cycle context TASK-12` | Показать контекст карточки из рабочего дерева и памяти проекта. |
| `harness-kit cycle reconcile` | Показать предлагаемые изменения этапов очереди в JSON; только чтение. |
| `harness-kit cycle next --session NAME` | Взять первую доступную карточку из таблицы очереди. Для просмотра добавьте `--check`. |
| `harness-kit cycle claim TASK-12` | Взять карточку под аренду; код 2 — карточка не подходит, бери следующую. |
| `harness-kit cycle heartbeat TASK-12` | Продлить аренду на длинном шаге. |
| `harness-kit cycle unclaim TASK-12` | Снять аренду; `--force` — владелец снимает чужую. |
| `harness-kit cycle pause` | Поставить автозадачу на паузу: `--session` или `--automation`. |
| `harness-kit cycle wake --count 2` | Разбудить задачи на паузе; `--session` — свою для эстафеты. |
| `harness-kit cycle accept-chain TASK-12` | Принять и слить всю цепочку. |

Записи приёмки лежат в git-каталоге и не коммитятся. Свежий клон требует
повторной приёмки.

## Автономный режим

Воркер работает без интерфейса с ролью, которой доверяет сторож:

```bash
harness-kit worker run --agent opencode
harness-kit worker install --agent opencode --every 60m
```

Чтобы убрать владельца из цикла, пока проверки зелёные, включите авто-приёмку:

```toml
[cycle]
auto = true

[verify]
command = ["codex", "exec", "--sandbox", "read-only"]
max_attempts = 3
```

Воркер вызывает `cycle submit`. Приёмщик проверяет спеку и план, затем результат.
При approve кит сливает ветку карточки в `main`. После `max_attempts` отказов
карточка получает `cycle hold` и ждёт вас.

## Оценки (evals)

Тесты проверяют код кита. Оценки проверяют, как живая модель следует правилам
кита. В наборе 20 кейсов: воркер `W-01…W-10`, ревьюер `R-01…R-07`,
проектировщик `D-01`, сессия владельца `O-01` и `O-02`.

```bash
harness-kit evals run --model <модель воркера> --reviewer-model <модель ревьюера>
```

Каждый кейс идёт в песочнице с фикстурой. Детерминированные проверки смотрят на
ветку, коммиты и журнал сторожа. Если нужна оценка текста, отдельная модель
читает рубрику. Флаги и устройство кейса — в [справочнике](docs/reference.ru.md#оценки-evals).

## Поддерживаемые агенты

| Агент | Сторож | Ревьюер |
|---|---|---|
| **ZCode** | `~/.zcode/cli/config.json` → `hooks.events.PreToolUse` | субагент `~/.zcode/agents/<reviewer>.md` |
| **Claude Code** | `.claude/settings.json` → `hooks.PreToolUse` | субагент `.claude/agents/<reviewer>.md` |
| **Codex** | `.codex/hooks.json` (подтвердите доверие: `/hooks`) | `review.runner = "command"`, `codex exec --sandbox read-only` |
| **OpenCode** | `.opencode/plugins/harness-guard.ts` | `review.runner = "command"`, `opencode run --agent <reviewer>` |

`init` также пишет агента-ревьюера, git-хуки и ссылку на запуск. Повторный запуск
безопасен: свои записи кит заменяет, чужие хуки сохраняет в `.bak-<время>`.

## Документация

- [Справочник](docs/reference.ru.md) — все команды, ключи политики и умолчания.
- [English version](README.md) — the same in English.
- [Пример политики](examples/harness.toml) — `harness.toml` с комментариями.
- [Changelog](CHANGELOG.md)
- [Участие](CONTRIBUTING.md)
- [Безопасность](SECURITY.md)

## Состояние и границы

- **Тесты:** 1177, зелёные в CI на Python 3.11, 3.12, 3.13 и 3.14. Ruff чистый.
- **Живые прогоны:** сторож и воркер проверены вживую на ZCode и OpenCode 2.3.0.
  Форматы хуков Claude Code и Codex взяты из документации и проверены тестами на
  образцах событий; живые прогоны ещё не делались.
- **Платформа:** Linux. Определение владельца читает `/proc`, воркер по
  расписанию использует таймеры systemd.
- **Граница:** это защита от ошибок агента, а не от злоумышленника. Запись,
  спрятанная в `python -c` или `eval`, может пройти. Владелец в своём терминале
  обходит git-хуки флагом `--no-verify`.

## Лицензия

MIT. См. [LICENSE](LICENSE).
