# ASTRO TG — архитектура и план реализации

**Статус:** проект предложения, ожидает одобрения. Код не пишется до утверждения.
**Корень проекта:** `/Users/reset/Projects/ASTRO TG`

## 1. Цели проекта

ASTRO TG — открытый Telegram-бот, который предоставляет LLM-агенту инструменты для работы с shell и файлами, выполняя их **только внутри изолированной виртуальной машины**.

Основные возможности:

- подключение разных LLM-провайдеров через `/login`;
- автоматическое получение списка моделей через `/models`;
- сохранение и восстановление диалогов;
- выполнение инструментов агента в отдельной VM;
- установка одной командой на Linux и macOS;
- поддержка systemd, OpenRC и launchd;
- работа без inline-кнопок;
- хранение API-ключей отдельно от обычной конфигурации;
- архитектура, пригодная для одного владельца и для небольшого списка разрешённых пользователей.

### Не входит в первую версию

- групповые чаты с rich-модерацией (мьюты, права по ролям внутри группы) — базовый групповой режим входит (см. §6.5);
- Windows в качестве хоста;
- Web UI;
- OAuth-авторизация через потребительские аккаунты Claude/OpenAI;
- распределённый запуск VM на нескольких хостах;
- голосовые сообщения и сложная обработка вложений;
- гарантированный подсчёт стоимости для всех провайдеров;
- высокоассертивная изоляция от целенаправленных атак на гипервизор.

---

## 2. Основные архитектурные решения

| Вопрос | Предлагаемое решение |
|---|---|
| Язык | Python 3.12+ |
| Telegram API | aiogram 3.x |
| HTTP к провайдерам | httpx с поддержкой async streaming |
| Локальная БД | SQLite через стандартный `sqlite3` |
| Получение Telegram updates | Long polling |
| VM на Linux | QEMU/KVM, Debian cloud image, cloud-init/NoCloud |
| VM на macOS | Lima, предпочтительно `vz`, QEMU как fallback |
| Связь с VM | SSH с отдельным ключом для каждой VM |
| Область VM | Одна VM на Telegram private chat, не на каждое сообщение |
| Workspace | Постоянный `/workspace` внутри VM |
| Пользователи | Режим одного владельца по умолчанию, allowlist и права администратора в модели данных |
| Конфигурация | TOML для обычных настроек, отдельный secrets-файл с правами `0600` |
| Лицензия | MIT |

### Почему aiogram, а не stdlib + requests

Подход исходного бота на stdlib подходит для простого proxy к одному OpenAI-compatible endpoint, но здесь появятся:

- параллельные диалоги;
- потоковые ответы провайдеров;
- длительное выполнение инструментов;
- отмена генерации;
- блокировки на уровне чатов;
- обработка ошибок Telegram;
- мастера `/login` и `/models`;
- фоновые задачи остановки VM.

aiogram 3 предоставляет асинхронный dispatcher, фильтры, middleware и корректную обработку жизненного цикла бота. При этом VM и провайдеры не привязываются к aiogram, поэтому Telegram-интерфейс можно будет заменить.

Long polling выбран потому, что он:

- не требует публичного IP и TLS-сервера;
- подходит для Alpine за NAT;
- упрощает установку;
- не требует открытия входящих портов.

---

## 3. Общая архитектура

```text
Telegram
   |
   | Long polling
   v
+------------------------------------------------------+
| ASTRO TG bot core — работает на хосте                |
|                                                      |
|  aiogram dispatcher                                  |
|       |                                              |
|  Access Control / Rate Limiting                      |
|       |                                              |
|  Command Router ----> Login / Models Wizards         |
|       |                                              |
|  Agent Orchestrator                                  |
|       |--------------------+                         |
|       |                    |                         |
|       v                    v                         |
|  Session Store        Provider Registry              |
|  SQLite               |                              |
|                       +--> Anthropic adapter         |
|                       +--> OpenAI adapter            |
|                       +--> Gemini adapter            |
|                       +--> OpenAI-compatible adapter |
|                            |                         |
|                            +--> llama.cpp            |
|                            +--> OpenCode/custom      |
|       |                                              |
|       v                                              |
|  Tool Gateway                                        |
|       |                                              |
|  Sandbox Manager                                     |
|       |----------------+                             |
+-------|----------------|-----------------------------+
        |                |
        v                v
  QEMU/KVM backend   Lima backend
        |                |
        +-------+--------+
                |
                | SSH, localhost forwarding / Lima SSH
                v
+------------------------------------------------------+
| Изолированная VM                                     |
|                                                      |
|  sshd                                                |
|  astro-guest helper                                  |
|       |                                              |
|       +--> shell                                     |
|       +--> read/write/list files                     |
|                                                      |
|  непривилегированный пользователь                    |
|  /workspace                                          |
+------------------------------------------------------+
```

### Главный инвариант безопасности

LLM и его инструменты **никогда не получают произвольный интерфейс выполнения команд на хосте**.

Провайдер может запросить только один из зарегистрированных инструментов. `Tool Gateway` проверяет схему аргументов и передаёт запрос в `Sandbox Manager`. В провайдер-адаптерах, Telegram-хендлерах и VM-helper не должно быть вызовов host shell.

API-ключи провайдеров в VM не передаются.

---

## 4. Основные компоненты и контракты

### 4.1. Agent Orchestrator

Отвечает за полный цикл:

1. Получить активную сессию.
2. Загрузить провайдера, модель и `ASTRO.md`.
3. Собрать контекст.
4. Отправить запрос провайдеру.
5. Передавать текстовые фрагменты в Telegram.
6. Если получен tool call:
   - проверить имя и аргументы;
   - запустить инструмент в VM;
   - добавить результат в контекст;
   - продолжить запрос к модели.
7. Сохранить сообщения, tool calls и usage.
8. Завершиться при финальном ответе, ошибке, отмене или достижении лимита итераций.

Предлагаемые ограничения по умолчанию:

- не более 20 итераций «модель → инструменты» на одно сообщение;
- не более 10 минут на весь цикл;
- один активный agent loop на чат;
- одна одновременная shell-операция на VM;
- явная отмена через `/cancel`.

### 4.2. Provider abstraction

Унифицированный интерфейс адаптера:

- `validate_credentials()` — проверка ключа и базового URL;
- `list_models()` — получение и нормализация моделей;
- `stream_chat()` — потоковая генерация;
- `capabilities()` — поддержка tool calling, streaming и usage.

Общие структуры данных:

- `ProviderConfig` — тип провайдера, base URL, идентификатор credentials, дополнительные параметры;
- `ModelInfo` — ID, отображаемое имя, возможности, context window, если известен;
- `ChatRequest` — сообщения, модель, инструменты, лимиты, session ID;
- `ProviderEvent` — текстовый фрагмент, tool call, usage, завершение или ошибка;
- `ToolCall` — ID, имя инструмента, JSON-аргументы;
- `Usage` — input/output tokens и provider-specific значения.

Адаптеры не обращаются к Telegram, SQLite или VM напрямую.

### 4.3. Session Store

Ответственность:

- активная сессия для каждого чата;
- список старых сессий;
- сообщения и tool events;
- summary после `/compact`;
- выбранные провайдер и модель;
- накопленный usage;
- связь чата с VM;
- состояние миграций БД.

SQLite запускается в WAL mode. Файл БД должен иметь права `0600`.

### 4.4. Sandbox Manager

Единый интерфейс:

- `ensure(chat_id)` — создать или запустить VM;
- `status(chat_id)` — получить состояние;
- `execute(chat_id, request)` — выполнить shell;
- `read_file()`, `write_file()`, `list_files()`;
- `stop(chat_id)` — остановить VM с сохранением диска;
- `reset(chat_id)` — удалить overlay и создать чистую VM;
- `reconcile()` — восстановить состояние после перезапуска бота.

Состояния VM:

- `absent`;
- `creating`;
- `ready`;
- `stopped`;
- `stopping`;
- `error`;
- `destroying`.

На каждый чат создаётся lock, чтобы два сообщения не запустили параллельное создание VM.

### 4.5. Tool Gateway

Начальный набор инструментов:

- `shell` — команда, cwd, timeout;
- `read_file` — путь и ограничение размера;
- `write_file` — путь, содержимое, режим overwrite/create;
- `list_files` — путь, глубина, лимит записей;
- `make_directory`.

Позже можно добавить `apply_patch`, поиск по файлам и Telegram file upload/download.

Ограничения:

- пути файловых инструментов интерпретируются относительно `/workspace`;
- запрещён выход через `..`;
- проверяются symlink-пути;
- stdout/stderr ограничиваются, например 64 KiB на поток;
- бинарные файлы ограничиваются отдельным лимитом;
- timeout и размер вывода нельзя неограниченно увеличить аргументами модели;
- окружение процесса создаётся из allowlist;
- SSH Agent Forwarding выключен.

---

## 5. Изолированная виртуальная машина

### 5.1. Рекомендуемый вариант

#### Linux: QEMU/KVM + cloud-init

Преимущества:

- настоящая VM, а не chroot;
- работает на Debian, Alpine и других дистрибутивах;
- KVM обеспечивает хорошую производительность;
- overlay-диски позволяют быстро создавать чистые окружения;
- user-mode networking не требует настройки bridge и root во время работы бота;
- подходит для OpenRC и systemd.

Недостатки:

- требуется установка QEMU;
- без KVM доступен только медленный TCG;
- нужно аккуратно управлять образами, портами и оставшимися процессами.

#### macOS: Lima

Преимущества:

- штатный способ запускать Linux VM;
- поддержка Apple Silicon и Intel;
- `vz` использует Virtualization.framework;
- Lima сама управляет SSH и конфигурацией VM;
- QEMU остаётся доступным fallback.

Недостатки:

- зависимость от Lima;
- стандартные шаблоны Lima могут монтировать домашний каталог хоста — для ASTRO TG это необходимо явно отключить.

### 5.2. Почему не Firecracker в MVP

Firecracker обеспечивает быстрый запуск microVM, но:

- поддерживает только Linux/KVM;
- требует отдельной подготовки kernel/rootfs;
- усложняет networking;
- требует собственного управления snapshot/lifecycle;
- не решает задачу macOS.

Его можно добавить позже как третий backend без изменения Agent Orchestrator.

### 5.3. Контейнерный fallback

Контейнер можно добавить позже только как явно названный `container` backend для разработки.

Он не должен называться эквивалентной VM-изоляцией:

- общий kernel с хостом;
- риск опасных mount и capabilities;
- Docker socket внутрь передавать нельзя;
- на macOS Docker всё равно использует собственную VM.

**chroot как security boundary не предлагать и не реализовать.**

### 5.3a. Native backend (без виртуалки)

Требование владельца: возможность установить ASTRO TG **без VM**, чтобы модель работала с хост-машиной напрямую.

- Backend `native` реализует тот же контракт SandboxManager (`execute`, `read_file`, `write_file`, `list_files`, `stop/reset` — no-op).
- Выбирается при установке (wizard: «isolated VM» / «direct host access») или в конфиге `sandbox.backend = "native"`.
- **Явные предупреждения** при выборе: модель получает доступ к файлам и shell хоста; prompt injection может привести к любым действиям на машине. Выбор требует текстового подтверждения в установщике.
- Разрешён только в single-user/owner режиме; в multi-user конфигурации установка на native блокируется (или требует явного флага `allow_unsafe_native = true`).
- Лимиты всё равно действуют: timeout на команды, лимит вывода, cwd по умолчанию — рабочий каталог workspace (`~/.local/share/astro-tg/workspace` или аналог), но запрет выхода из workspace НЕ применяется (в этом смысл режима).
- `/status` показывает «sandbox: native (direct host access)» — режим всегда виден.
- VM-режим остаётся значением по умолчанию и рекомендуется в README; native описывается в отдельном разделе с предупреждением.

### 5.4. Область изоляции

Предлагается разделить два понятия:

- **Conversation Session** — история диалога;
- **Sandbox** — VM и файловое окружение чата.

По умолчанию:

- одна VM на private chat;
- все сессии одного чата используют один `/workspace`;
- `/new` создаёт новый диалог, но сохраняет файлы;
- `/clear` очищает контекст, но не файлы;
- `/sandbox reset` — единственная команда полного пересоздания окружения.

Это уменьшает количество VM и соответствует привычной работе coding-агента. В конфигурации можно заложить режимы `scope=chat|user|session`, но в MVP реализовать только `chat`.

VM разных пользователей и разных чатов не разделяют диски.

### 5.5. Создание VM

1. Проверить наличие базового образа и его SHA256.
2. Создать qcow2 overlay поверх read-only backing image.
3. Создать каталог VM с правами `0700`.
4. Сгенерировать отдельную SSH keypair.
5. Подготовить NoCloud seed:
   - создать пользователя `astro`;
   - установить публичный ключ;
   - создать `/workspace`;
   - отключить парольный SSH login;
   - установить и настроить `astro-guest`;
   - применить сетевые правила.
6. Запустить VM через выбранный backend.
7. Дождаться SSH readiness с общим timeout.
8. Проверить версию guest helper и доступность workspace.
9. Пометить VM как `ready`.

Для Lima используется отдельный instance на чат с эквивалентной cloud-init конфигурацией.

### 5.6. Tool Execution Bridge

Транспорт MVP — SSH:

- QEMU пробрасывает guest port 22 на случайный loopback-порт хоста;
- Lima использует собственную SSH-конфигурацию;
- внешних входящих подключений нет;
- проверяется host key;
- используется отдельный ключ VM;
- парольная аутентификация выключена.

Внутри VM устанавливается небольшой `astro-guest`, вызываемый только через SSH. Он отвечает за:

- структурированные запросы и ответы;
- запуск процесса в отдельной process group;
- принудительное завершение по timeout;
- потоковую передачу stdout/stderr;
- корректную отмену;
- ограничение вывода;
- файловые операции в workspace.

Отдельный публичный HTTP/RPC-сервер внутри VM не нужен.

### 5.7. Ресурсы по умолчанию

- 2 vCPU;
- 2–4 GiB RAM;
- 10–20 GiB qcow2 overlay;
- 120 секунд на shell-команду по умолчанию;
- максимум 10 минут на agent loop;
- одна активная VM на чат;
- глобальный лимит одновременно запущенных VM;
- глобальный лимит создаваемых overlay-дисков;
- idle timeout 30 минут.

После idle timeout VM останавливается, но её диск сохраняется. При следующем tool call она запускается снова.

Фоновый reaper должен:

- останавливать idle VM;
- убирать зависшие процессы создания;
- освобождать loopback-порты;
- помечать нештатно исчезнувшие VM как `error`;
- не удалять workspace автоматически.

### 5.8. Сеть

Режимы:

- `network=on` — исходящий интернет разрешён;
- `network=off` — VM изолирована от внешней сети.

По умолчанию разумно включить интернет для установки пакетов и клонирования репозиториев, но:

- не использовать bridge;
- не монтировать каталоги хоста;
- запретить доступ к cloud metadata `169.254.169.254`;
- по возможности заблокировать обращения к host gateway и приватной LAN;
- не пробрасывать наружу сервисы VM;
- не передавать провайдерские ключи в guest environment.

По умолчанию пользователь VM не имеет sudo. Опция `guest_sudo=true` может быть добавлена для доверенного single-user режима, но должна явно снижать сетевые и внутригостевые гарантии.

---

## 6. Провайдеры и модели

### 6.1. Пресеты `/login`

1. Anthropic Claude.
2. OpenAI.
3. Google Gemini.
4. OpenRouter.
5. DeepSeek.
6. xAI.
7. llama.cpp.
8. OpenAI-compatible.
9. Custom.

Все провайдеры подключаются по API key, кроме llama.cpp, где ключ может быть пустым.

### 6.2. Адаптеры

#### Anthropic

- native Messages API;
- streaming events;
- native tool use;
- `x-api-key` и обязательный `anthropic-version`;
- получение моделей через `/v1/models`;
- поддержка pagination.

#### OpenAI

Для MVP использовать Chat Completions-compatible API, поскольку он поддерживается наибольшим количеством сервисов. Responses API можно добавить отдельной возможностью позже.

#### Gemini

- native `generateContent` / `streamGenerateContent`;
- преобразование сообщений и tool calls в общий формат;
- ключ предпочтительно передавать в заголовке, а не в query string;
- фильтрация моделей по поддержке `generateContent`.

#### OpenAI-compatible

Общий адаптер для:

- llama.cpp;
- OpenCode;
- OpenRouter;
- DeepSeek;
- xAI;
- самостоятельно развёрнутых серверов;
- custom endpoint.

Параметры пресета:

- base URL;
- API key или его отсутствие;
- auth header type;
- путь models endpoint;
- поддержка tools;
- optional per-chat session header.

Поддержка session header важна для совместимости с исходным OpenCode-ботом: стабильный UUID сессии ASTRO TG передаётся в настроенном HTTP-заголовке.

### 6.3. Парсинг моделей

Поддерживаемые форматы:

- OpenAI-compatible: `data[].id`;
- Anthropic: `data[].id`, `display_name`, pagination;
- Gemini: `models[].name`, `displayName`, `supportedGenerationMethods`.

Правила:

- удалять префикс `models/` у Gemini;
- исключать модели без генерации текста;
- сортировать по display name, сохраняя provider ID;
- кешировать список на 10 минут;
- поддержать `/models refresh`;
- при ошибке endpoint показывать понятное сообщение;
- разрешить ручной выбор через `/model <model_id>`.

Для custom endpoint с нестандартным форматом в MVP предусмотреть ручной ввод модели. Настраиваемые JSONPath/JSONPointer mapping можно добавить позже.

### 6.4. Мастера без кнопок

`/login` выводит нумерованный список обычным текстом. Пользователь отправляет номер.

API key не передаётся аргументом команды. Бот просит отправить его следующим сообщением:

- сообщение с ключом не попадает в историю LLM;
- ключ не пишется в лог;
- Telegram-сообщение удаляется, если Bot API это позволяет;
- мастер имеет timeout 10 минут;
- `/cancel` отменяет мастер.

`/models` работает аналогично: нумерованные страницы, `/models next`, `/models prev`, выбор номером.

Reply keyboard и inline keyboard не используются.

### 6.5. Групповой режим

Режим полного участия в группах (как у исходного приватного бота):

- **Триггер ответа — только @упоминание** (`@bot_name <текст>`). Сообщения без упоминания полностью игнорируются. Упоминание вырезается из текста перед отправкой модели.
- **Allowlist действует**: упоминание от пользователя не из allowlist игнорируется молча.
- **Модель и сессия — на весь чат**, не на пользователя: сессии уже ключуются по `chat_id`, поэтому всё (история, workspace в VM-режиме, usage) общее для группы.
- **Выбор модели в группах**: `/model <id> [low|medium|high]` — одной командой, без мастера (мастера `/login`/`/models` с вводом ключей в группах запрещены — ключ в группе увидят все; провайдер наследуется из private-чата владельца).
- Провайдер для группы берётся из подключения владельца (админа) в его private-чате — группа не хранит собственных ключей.
- Команды `/new`, `/clear`, `/compact` в группах доступны только админу/владельцу (чтобы любой участник не мог вытереть общую историю).
- `chats.groups_enabled = true` по умолчанию; `private_chats_only` переименовывается/уточняется: при false группы работают, при true — только личка.
- Очистка чата (`wipe_chat`) в группах ограничена правами Bot API (бот может удалять свои сообщения; чужие — только если админ группы с правом удаления). В README зафиксировать.

---

## 7. Команды

### Подключение и модели

| Команда | Поведение |
|---|---|
| `/login` | Добавить или обновить провайдера |
| `/logout` | Удалить выбранные credentials после подтверждения |
| `/providers` | Показать подключённые провайдеры без ключей |
| `/models` | Выбрать модель текущего провайдера |
| `/models refresh` | Обновить кеш моделей |
| `/model <id> [low\|medium\|high]` | Вручную задать модель, опционально глубину размышлений; применяется на весь чат. Без аргументов — текущая модель и подсказка. В группах — основная команда выбора (вместо мастера `/models`) |

### Сессии

| Команда | Поведение |
|---|---|
| `/new` | Сохранить контекст сессии для `/resume`, затем удалить все сообщения бота в чате Telegram, затем вывести стартовое сообщение с инфой о новой сессии и ASCII-маскотом (прямоугольник с глазами, в стиле Kimi Code CLI) |
| `/clear` | То же самое (очистка чата + стартовое сообщение с маскотом), но контекст **не сохраняется** — сессия удаляется полностью; модель и workspace остаются |
| `/sessions` | Показать resumable-сессии |
| `/resume <id>` | Переключиться на сессию |
| `/rename <name>` | Переименовать текущую сессию |
| `/delete <id>` | Удалить сессию после текстового подтверждения |
| `/init` | Исследовать workspace и создать `/workspace/ASTRO.md` |
| `/compact` | Сжать контекст через summary, затем удалить все сообщения бота в чате, затем стартовое сообщение с маскотом, затем сообщение «session compacted» |

`ASTRO.md` загружается в системный контекст последующих запросов. Сырая история при `/compact` сохраняется, но из активного контекста исключается.

### Работа агента

| Команда | Поведение |
|---|---|
| `/cancel` | Отменить генерацию или выполняемый инструмент |
| `/retry` | Повторить последний пользовательский запрос |
| `/usage` | Показать tokens, число вызовов и доступные provider usage |
| `/status` | Провайдер, модель, session ID, VM state, uptime |
| `/help` | Справка |
| `/start` | Первичная регистрация и краткая инструкция |

### Sandbox

| Команда | Поведение |
|---|---|
| `/sandbox` | Состояние VM |
| `/sandbox stop` | Остановить VM с сохранением диска |
| `/sandbox restart` | Перезапустить VM |
| `/sandbox reset` | Полностью пересоздать workspace после подтверждения |

### Администрирование multi-user режима

- `/allow <telegram_user_id>`;
- `/deny <telegram_user_id>`;
- `/users`.

Эти команды доступны только администратору. Их можно исключить из первого MVP, сохранив редактирование allowlist через конфигурацию.

---

## 8. Конфигурация и хранение

### Linux

- приложение: `/opt/astro-tg`;
- конфигурация: `/etc/astro-tg`;
- состояние: `/var/lib/astro-tg`;
- SQLite: `/var/lib/astro-tg/astro-tg.db`;
- VM overlays: `/var/lib/astro-tg/sandboxes`;
- базовые образы: `/var/lib/astro-tg/images`;
- secrets: `/etc/astro-tg/secrets.json`.

### macOS

Для пользовательской установки:

- конфигурация и состояние: `$HOME/Library/Application Support/ASTRO TG`;
- LaunchAgent: `$HOME/Library/LaunchAgents`;
- приложение и venv: выбранный prefix установщика.

### Разделение данных

**TOML config:**

- allowed users;
- admin IDs;
- выбранный sandbox backend;
- ресурсы VM;
- network mode;
- пути;
- лимиты;
- log level.

**Secrets store:**

- Telegram bot token;
- provider API keys;
- одноразовые setup secrets, если они есть.

**SQLite:**

- пользователи;
- провайдеры без ключей;
- модели и кеш;
- сессии;
- сообщения;
- tool events;
- usage;
- metadata VM.

Права:

- secrets — `0600`;
- SQLite — `0600`;
- приватные SSH keys — `0600`;
- config directory — `0750` или `0700`;
- state directory — `0700`;
- записи выполняются атомарно через temporary file + rename;
- процесс стартует с `umask 077`;
- при небезопасных правах бот выдаёт предупреждение или отказывается стартовать.

`chmod 600` не является шифрованием. В MVP это осознанный компромисс для headless-сервиса. Позже можно добавить systemd credentials, age/sops или OS keyring, не меняя интерфейс `SecretStore`.

---

## 9. Single-user и multi-user

Рекомендуемый MVP — **single-owner**, но все записи сразу привязываются к `telegram_user_id`.

- Первый администратор задаётся при установке.
- Дополнительные ID перечисляются в allowlist.
- Username для авторизации не используется, только числовой ID.
- Неавторизованные запросы игнорируются или получают минимальный отказ.
- Поддерживаются только private chats.
- Провайдеры и ключи принадлежат конкретному пользователю.
- VM и сессии разных чатов не пересекаются.
- Глобальные лимиты VM не может исчерпать один пользователь без ограничения.

Для удобства установки можно реализовать безопасный first-run pairing:

1. Установщик генерирует одноразовый код.
2. Пользователь отправляет `/claim <code>` в private chat.
3. Бот назначает его владельцем.
4. Код удаляется.
5. `/claim` больше не работает.

Это избавляет от необходимости заранее узнавать Telegram ID.

В multi-user режиме произвольные custom base URL создают SSRF-риск на хосте. Поэтому управление custom providers по умолчанию должно быть доступно только администратору. Для llama.cpp loopback разрешается отдельным явным пресетом.

---

## 10. Установщик

### Формат

`install.sh` должен быть небольшим POSIX-shell bootstrap:

1. Определить ОС, архитектуру и init system.
2. Проверить Python и базовые зависимости.
3. Запустить основной интерактивный wizard на Python.

Так логика не дублируется на сложном shell-коде, а bootstrap остаётся совместимым с macOS.

### Поддерживаемые окружения

Первый релиз:

- Debian/Ubuntu + systemd;
- Alpine Linux + OpenRC;
- macOS + launchd + Lima.

Дополнительно:

- Fedora/RHEL и Arch можно определять автоматически, но добавлять после тестирования;
- Linux без KVM предупреждает о медленном TCG;
- macOS без поддерживаемой виртуализации получает понятную ошибку.

### Этапы установки

1. **Preflight**
   - архитектура x86_64/aarch64;
   - свободное место;
   - Python 3.12+;
   - `/dev/kvm` на Linux;
   - наличие QEMU или Lima;
   - права root только для системных операций.

2. **Зависимости**
   - Python, venv, pip;
   - QEMU и qemu-img на Linux;
   - SSH client;
   - Lima на macOS;
   - curl и утилиты проверки SHA256.

3. **Wizard**
   - Telegram bot token — запрашивается интерактивно при установке (вводится в терминале, не передаётся аргументом), установщик сам записывает его в secrets-файл с правами `0600`; отдельного ручного редактирования secrets.json не требуется;
   - Telegram admin ID или first-run pairing;
   - дополнительные allowed users;
   - backend;
   - ресурсы VM;
   - network on/off;
   - каталог установки;
   - опциональная настройка первого провайдера.

4. **Приложение**
   - создать service user `astro-tg` на Linux;
   - создать venv;
   - установить pinned dependencies;
   - создать каталоги с безопасными правами;
   - записать config и secrets.

5. **VM bootstrap**
   - скачать официальный Debian cloud image соответствующей архитектуры;
   - проверить SHA256;
   - сохранить read-only базовый образ;
   - установить guest helper в provisioning assets;
   - выполнить smoke test создания VM.

6. **Service**
   - systemd unit на systemd;
   - OpenRC service на Alpine;
   - LaunchAgent на macOS;
   - включить автозапуск;
   - запустить сервис.

7. **Проверка**
   - процесс запущен;
   - config доступен;
   - БД создана;
   - Telegram token валиден;
   - VM smoke test пройден;
   - вывести `/start`, `/login`, `/models`.

### Дополнительные сценарии

- `install.sh` не должен молча удалять существующую конфигурацию;
- повторный запуск предлагает upgrade/reconfigure;
- uninstall сначала сохраняет config/state;
- удаление secrets, БД и VM выполняется только после отдельного подтверждения;
- образ не скачивается без проверки контрольной суммы;
- не рекомендовать `curl | sh` как единственный способ установки.

Сервис бота работает не от root. Root нужен установщику для создания пользователя, каталогов и service unit.

---

## 11. Предлагаемая структура проекта

- `pyproject.toml` — пакет, зависимости, entry points.
- `README.md` — установка и использование.
- `LICENSE` — MIT.
- `CHANGELOG.md` — история релизов.
- `install.sh` — bootstrap установщика.
- `uninstall.sh` — безопасное удаление.
- `astro_tg/__main__.py` — запуск бота и CLI.
- `astro_tg/config.py` — загрузка и проверка TOML.
- `astro_tg/logging.py` — structured logs и redaction.
- `astro_tg/bot/dispatcher.py` — aiogram lifecycle.
- `astro_tg/bot/middlewares.py` — allowlist, roles, rate limit.
- `astro_tg/bot/commands/` — хендлеры команд.
- `astro_tg/bot/wizards.py` — `/login`, `/models`.
- `astro_tg/agent/orchestrator.py` — agent loop.
- `astro_tg/agent/context.py` — сборка контекста и compaction.
- `astro_tg/providers/base.py` — общий интерфейс и типы.
- `astro_tg/providers/registry.py` — registry пресетов.
- `astro_tg/providers/anthropic.py`.
- `astro_tg/providers/openai_compatible.py`.
- `astro_tg/providers/gemini.py`.
- `astro_tg/storage/database.py` — SQLite и migrations.
- `astro_tg/storage/sessions.py`.
- `astro_tg/storage/secrets.py`.
- `astro_tg/tools/gateway.py` — allowlist и schema validation.
- `astro_tg/sandbox/manager.py` — lifecycle и locks.
- `astro_tg/sandbox/base.py` — backend contract.
- `astro_tg/sandbox/qemu.py`.
- `astro_tg/sandbox/lima.py`.
- `astro_tg/sandbox/ssh_bridge.py`.
- `astro_tg/installer/` — wizard и ОС-specific установка.
- `guest/astro_guest/` — guest-side helper.
- `packaging/systemd/astro-tg.service`.
- `packaging/openrc/astro-tg`.
- `packaging/launchd/org.astrotg.bot.plist`.
- `packaging/cloud-init/` — provisioning templates.
- `tests/unit/`.
- `tests/integration/`.
- `tests/fixtures/providers/`.

Зависимости должны фиксироваться совместимыми диапазонами, а релизный lock-файл можно добавить после стабилизации.

---

## 12. Безопасность

### Обязательные меры

- Только allowlist числовых Telegram user IDs.
- В группах бот отвечает только на @упоминания и только пользователям из allowlist; сообщения чужих людей и без упоминания игнорируются. Опция `chats.groups_enabled` (по умолчанию true, можно выключить).
- Bot token и provider keys отделены от TOML и БД.
- Secrets и private keys имеют права `0600`.
- Логи не содержат Authorization headers, API keys, bot token и тела credentials.
- Содержимое сообщений и shell-команд по умолчанию не логируется.
- Provider keys не передаются в VM.
- Нет host mounts в Lima/QEMU.
- Нет SSH agent forwarding.
- Нет bridge networking.
- Нет host shell tool.
- Все tool calls проходят через фиксированный allowlist.
- Все shell jobs имеют timeout и output limit.
- VM запускаются с per-chat overlay.
- `/sandbox reset`, `/delete` и `/logout` требуют текстового подтверждения.
- Входящие файлы и clone-репозитории считаются недоверенными.
- Telegram output отправляется как plain text либо со строгим escaping.
- Длинные ответы разбиваются с учётом лимита Telegram 4096 символов.
- На команды и генерации действует rate limit.

### Остаточные риски, которые нужно описать в README

- VM не исключает уязвимости гипервизора.
- Outbound network позволяет агенту отправлять данные наружу.
- Prompt injection может заставить агента выполнить нежелательные действия внутри VM.
- Если пользователь вводит секреты в shell, они могут попасть в историю VM или диалога.
- API keys в secrets-файле не зашифрованы на диске.
- Custom provider URL может быть использован для SSRF, поэтому в multi-user режиме должен быть ограничен.
- `guest_sudo=true` уменьшает внутригостевые ограничения.

---

## 13. Надёжность и наблюдаемость

- Provider list requests имеют connect/read timeout.
- Ошибки 429 и 5xx обрабатываются с экспоненциальной задержкой и jitter.
- Повтор генерации после неизвестного результата не должен автоматически повторять уже выполненные tool calls.
- Каждый tool call имеет уникальный ID и сохраняется до и после выполнения.
- После рестарта бот выполняет `SandboxManager.reconcile()`.
- SQLite migrations версионируются через `user_version`.
- Перед миграцией создаётся резервная копия БД.
- `/status` не раскрывает base URL с секретами, ключи или полные пути других пользователей.
- Логируются только metadata: provider, model ID, duration, status, token usage, tool name, exit code.
- Graceful shutdown прекращает приём новых задач и отменяет активные SSH sessions.
- VM можно оставить остановленными; обязательное удаление при остановке бота не требуется.

### Очистка чата Telegram (`/new`, `/clear`, `/compact`)

- Бот отслеживает ID всех отправленных им сообщений в каждом чате (Message Tracker, таблица в SQLite).
- «Удалить весь чат» = удалить все трекнутые сообщения бота в этом чате; пользовательские сообщения бот удалить не может (ограничение Bot API).
- Bot API позволяет удалять сообщения бота без ограничения по времени в private chats — трекать IDs всё равно нужно, перебор всех ID невозможен.
- Команды `/new`, `/clear`, `/compact` выполняют очистку чата + выводят стартовое сообщение с ASCII-маскотом (прямоугольник с глазами, стиль Kimi Code CLI) и информацией о сессии.
- `/compact`: сначала summary контекста, потом очистка чата, потом стартовое сообщение с маскотом, потом отдельное сообщение «session compacted».
- Стартовое сообщение содержит: session ID, модель/провайдер, состояние workspace.

---

## 14. Тестирование

### Unit tests

- парсеры моделей OpenAI, Anthropic, Gemini;
- pagination;
- нормализация streaming events;
- tool call aggregation;
- разрешение и отказ allowlist;
- `/new`, `/clear`, `/resume`, `/compact`;
- секреты не появляются в логах;
- нормализация путей workspace;
- timeouts и output truncation;
- выбор QEMU/Lima backend;
- SQLite migrations.

### Integration tests

- fake OpenAI-compatible server;
- fake Anthropic/Gemini fixtures;
- llama.cpp-compatible endpoint;
- OpenCode session header;
- agent loop с mock tool calls;
- восстановление сессии после рестарта;
- создание, остановка и повторный запуск QEMU VM;
- Lima smoke test на macOS;
- `/cancel` во время долгого shell;
- уничтожение overlay при `/sandbox reset`.

### Критичный приёмочный тест изоляции

Агент получает инструкцию создать и изменить файлы через shell. После выполнения:

- файлы существуют в `/workspace` внутри VM;
- на хосте нет аналогичных изменений;
- VM не имеет host mounts;
- guest environment не содержит API keys;
- попытка обратиться к host tool API отсутствует как возможность.

---

## 15. Поэтапный план реализации

### Фаза 1. Каркас и конфигурация
Пакет, конфигурация, logging, CLI, aiogram long polling, `/start`, `/help`, `/status`, allowlist, graceful shutdown, secrets.
**Milestone:** бот запускается и отвечает только разрешённому пользователю.

### Фаза 2. SQLite и сессии
Users, sessions, messages/events, active session, `/new`, `/clear`, `/sessions`, `/resume`, `/rename`, `/delete`, migrations.
**Milestone:** сессии переживают перезапуск сервиса.

### Фаза 3. Provider abstraction
Registry, OpenAI-compatible / Anthropic / Gemini адаптеры, secrets store, `/login`, `/logout`, `/providers`, `/models`, model cache, custom и llama.cpp пресеты, optional per-chat session header.
**Milestone:** подключение минимум трёх провайдеров с реальными списками моделей.

### Фаза 4. Базовый диалог без инструментов
Streaming, сохранение сообщений, `/cancel`, `/retry`, usage, context limits, `/compact`.

**Цикл ответа на запрос (обязательно):**
1. Поступает запрос пользователя.
2. Бот немедленно отправляет сообщение-заглушку со случайным «спиннер-глаголом» из космического списка (Orbiting, Triangulating, Warp­ing, Dodging asteroids, Consulting star charts и т.п. — полный список в `astro_tg/bot/spinner.py`), например: `Orbiting…`.
3. При начале стрима заглушка удаляется, ответ отправляется сообщением (трекается для wipe).
4. Под ответом — подпись в Telegram-цитате (`<blockquote>`): `Astro RnD / <model_id> / <XX t/s>` (средняя скорость генерации, tokens/sec, по usage/времени стрима).

**Milestone:** полноценный многопровайдерный чат с восстанавливаемыми сессиями.

### Фаза 5. Linux Sandbox
QEMU/KVM backend, образ + checksum, cloud-init/NoCloud, per-chat overlay, SSH bridge, guest helper, shell/file tools, lifecycle, locks, limits, idle reaper.
**Milestone:** на Debian и Alpine команды агента выполняются только внутри VM.

### Фаза 6. Полный agent loop
Provider tool calling + Tool Gateway + Sandbox Manager, сохранение tool events, лимиты итераций, отмена process groups, `/sandbox` команды, `/init` и `ASTRO.md`.
**Milestone:** LLM самостоятельно исследует workspace, изменяет файлы и запускает команды в VM.

### Фаза 7. macOS backend
Lima instance manager, `vz` и QEMU fallback, отключение host mounts, общий SSH/tool contract, reconciliation, launchd.
**Milestone:** тот же agent loop проходит integration tests на macOS.

### Фаза 8. Установщик
Preflight, зависимости, wizard, first-run pairing, systemd/OpenRC/launchd units, image bootstrap, upgrade/reconfigure, uninstall, smoke test.
**Milestone:** чистая установка одним сценарием на Debian, Alpine и macOS.

### Фаза 9. Hardening и публичный релиз
Security review, тесты redaction, resource exhaustion tests, документация, MIT LICENSE, README, release.
**Milestone:** репозиторий готов к публикации.

---

## 16. Структура README

1. Название и краткое описание.
2. Возможности.
3. Архитектурная диаграмма.
4. Предупреждение о безопасности и границах VM isolation.
5. Поддерживаемые ОС.
6. Быстрая установка.
7. Установка на Alpine/OpenRC.
8. Установка на Debian/systemd.
9. Установка на macOS/Lima.
10. First-run pairing и allowed users.
11. `/login` и поддерживаемые провайдеры.
12. Настройка llama.cpp.
13. Настройка custom OpenAI-compatible endpoint.
14. Команды бота.
15. Жизненный цикл сессий и VM.
16. Ограничения ресурсов.
17. Расположение config, secrets, БД и образов.
18. Обновление и удаление.
19. Troubleshooting KVM, Lima, SSH и Telegram.
20. Development и запуск тестов.
21. Security disclosure.
22. Лицензия.

---

## 17. Лицензия

**MIT**.

В репозиторий не должны попасть код, секреты, конфигурация или внутренние ресурсы приватного `@AstroRnD_Lyra_agent_Bot`. ASTRO TG — независимая реализация, не связанная с Telegram, Anthropic, OpenAI или владельцами исходного бота.

---

## 18. Параметры для утверждения

1. Python 3.12 + aiogram 3 + httpx + SQLite.
2. QEMU/KVM на Linux и Lima на macOS.
3. Одна постоянная VM на private chat, а не на каждую сессию.
4. `/new` сохраняет workspace; очистка через `/sandbox reset`.
5. Private chats — основной режим; групповой режим (ответы только по @упомоминанию, модель/сессия на весь чат через `/model <id> [effort]`) входит в первую версию, отключается конфигом.
6. Single-owner по умолчанию, allowlist и multi-user-ready модель данных.
7. Secrets в отдельном файле `0600`, без шифрования на диске в MVP.
8. Outbound network в VM включён по умолчанию, с возможностью `network=off`.
9. Guest sudo выключен по умолчанию.
10. Firecracker и container backend не входят в MVP; native backend (прямой доступ к хосту, без VM) входит — opt-in с предупреждениями, только single-user.
11. Первый релиз официально поддерживает Debian/Ubuntu, Alpine и macOS.
12. Лицензия MIT.
