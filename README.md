# Личный бот-агрегатор фриланс-заказов

Автоматически собирает новые заказы из Telegram-чатов/каналов и RSS-лент (FL.ru, Freelancehunt и др.), отсеивает спам/вакансии/резюме двухуровневым фильтром (ключевые слова + опционально Gemini AI), убирает дубли за 7 дней и присылает компактные карточки с кнопками в ваш Telegram.

Работает бесплатно на **GitHub Actions** каждые 15 минут. Состояние (курсоры и SHA-256 хэши, без текстов и личных данных) хранится в GitHub Release с тегом `monitor-state`.

---

## Быстрая настройка (по шагам)

### Шаг 1. Подготовьте Telegram-бота для получения уведомлений
1. Откройте [@BotFather](https://t.me/BotFather), создайте нового бота командой `/newbot` и скопируйте **`BOT_TOKEN`**.
2. Откройте созданного бота и нажмите **Start** (или добавьте бота в свой приватный канал/группу как администратора).
3. Узнайте свой **`TARGET_CHAT_ID`**: напишите [@userinfobot](https://t.me/userinfobot) (для лички это ваш числовой ID; для канала — ID вида `-100...`).

### Шаг 2. Получите `TG_API_ID` и `TG_API_HASH` (для чтения чатов)
> Если хотите сначала проверить только RSS (без Telegram-чатов), этот шаг можно пропустить.

1. Перейдите на [my.telegram.org/apps](https://my.telegram.org/apps) и войдите под своим номером Telegram.
2. Создайте приложение (название и платформа любые).
3. Скопируйте **`App api_id`** (`TG_API_ID`) и **`App api_hash`** (`TG_API_HASH`).
4. Вступите своим аккаунтом в нужные публичные чаты из списка в [SOURCES.md](SOURCES.md) и включите их в [config.json](config.json) (`"enabled": true`).

### Шаг 3. Сгенерируйте `TG_STRING_SESSION` локально
Откройте терминал в папке проекта и выполните:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

Запустите генератор сессии:

```powershell
python generate_session.py
```

Скрипт попросит `TG_API_ID`, `TG_API_HASH`, номер телефона и код из Telegram. После входа он напечатает строку **`TG_STRING_SESSION`** и предложит показать список всех ваших чатов с их `@username` и `chat_id`.

Чтобы позже просто посмотреть список чатов заново:

```powershell
python generate_session.py --list-chats
```

> **Важно:** никому не передавайте `TG_STRING_SESSION` и не коммитьте файл `.env` в Git.

### Шаг 4. (Опционально) Включите AI-фильтр Gemini
1. Получите бесплатный API-ключ в [Google AI Studio](https://aistudio.google.com/apikey).
2. Сохраните его как **`GEMINI_API_KEY`**.
3. Если ключ не задан или API временно недоступен, бот автоматически переключится на фильтр 1-го уровня (заказы не потеряются).

---

## Первый тестовый запуск локально (`--dry-run`)

В режиме `--dry-run` бот ничего не отправляет в Telegram и не сохраняет состояние — просто печатает найденные карточки в консоль:

```powershell
python -m src.main --dry-run --no-remote-state
```

Если всё ок, можно сделать реальный локальный прогон (отправит карточки в Telegram и сохранит локальный `state.json`):

```powershell
python -m src.main --no-remote-state
```

---

## Запуск на GitHub Actions (раз в 15 минут)

1. Загрузите репозиторий на GitHub (лучше сделать его **Private**).
2. Перейдите в **Settings → Secrets and variables → Actions → New repository secret** и добавьте секреты:

| Секрет | Обязательно? | Что внутри |
| --- | --- | --- |
| `BOT_TOKEN` | Да | Токен бота от @BotFather |
| `TARGET_CHAT_ID` | Да | Ваш Telegram ID или ID приватного канала |
| `TG_API_ID` | Для TG-чатов | Число с my.telegram.org |
| `TG_API_HASH` | Для TG-чатов | Строка с my.telegram.org |
| `TG_STRING_SESSION` | Для TG-чатов | Строка из `generate_session.py` |
| `GEMINI_API_KEY` | Опционально | Ключ из Google AI Studio |

> `GITHUB_TOKEN` добавлять вручную не нужно — GitHub подставляет его автоматически.

3. Откройте вкладку **Actions → Freelance Order Monitor → Run workflow**.
   - Сначала запустите с галочкой **`dry_run = true`** и посмотрите логи.
   - Затем запустите с **`dry_run = false`**. Дальше бот будет запускаться сам каждые 15 минут.

---

## Частые вопросы

- **Пришло сообщение о критической ошибке Telegram-сессии:** перевыпустите `TG_STRING_SESSION` через `python generate_session.py` и обновите секрет в GitHub.
- **Как добавить новый чат или изменить ключевые слова:** отредактируйте [config.json](config.json) и запушьте изменения.
