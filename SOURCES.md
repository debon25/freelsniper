# Источники заказов для бота-агрегатора

Все источники ниже проверены вручную через HTTP-запросы на актуальность и доступность. В список вошли только живые публичные Telegram-чаты/каналы с `@username` и рабочие RSS-ленты с валидным XML.

> **Важно:** чтобы userbot (Telethon) мог читать сообщения из Telegram-чатов и каналов, рекомендуется вступить в нужные чаты с того же аккаунта Telegram, для которого сгенерирована `TG_STRING_SESSION`. Для публичных каналов Telethon может читать историю и без подписки, но для чатов и стабильной работы лучше подписаться.

---

## 1. Telegram-чаты и каналы (13 источников)

Ниша: **Telegram-боты на Python (aiogram), парсинг данных, скрипты/автоматизация, API-интеграции, AI/LLM-автоматизация**.

| № | Название | Ссылка (`target`) | Тип | Что публикуют |
|---|----------|-------------------|-----|---------------|
| 1 | **Python — вакансии и аналитика** | [t.me/python_jobs](https://t.me/python_jobs) (`@python_jobs`) | Чат | Вакансии, part-time и разовые подработки по Python, ботам, парсерам и скриптам |
| 2 | **Python Job** | [t.me/job_python](https://t.me/job_python) (`@job_python`) | Канал | Проектные задачи и вакансии по Python (фильтр отсечёт штатные офисные вакансии) |
| 3 | **Работа для программиста \| IT вакансии** | [t.me/program_job](https://t.me/program_job) (`@program_job`) | Канал | Прямые заказы от заказчиков на разработку и IT-проекты |
| 4 | **IT Фриланс \| Вакансии** | [t.me/FreeVacanciesIT](https://t.me/FreeVacanciesIT) (`@FreeVacanciesIT`) | Канал | Разовая работа, проектные контракты и IT-фриланс |
| 5 | **IT Jobs \| вакансии, фриланс** | [t.me/it_vac](https://t.me/it_vac) (`@it_vac`) | Канал | IT-заказы и фриланс-проекты (резюме исполнителей отсеиваются фильтром) |
| 6 | **ФРИЛАНС БИРЖА \| ФРИЛАНС ЧАТ** | [t.me/freelance_birzha](https://t.me/freelance_birzha) (`@freelance_birzha`) | Чат | Крупный живой чат заказчиков и исполнителей: боты, парсинг, скрипты, сайты |
| 7 | **Работа ФРИЛАНС — ЧАТ** | [t.me/onlayn_rabota](https://t.me/onlayn_rabota) (`@onlayn_rabota`) | Чат | Один из самых активных фриланс-чатов в TG, большой поток прямых задач |
| 8 | **ФРИЛАНС ЧАТ** | [t.me/chat_frilans](https://t.me/chat_frilans) (`@chat_frilans`) | Чат | Живой чат с разовыми заказами от предпринимателей и агентств |
| 9 | **Работа в Telegram** | [t.me/tgwork](https://t.me/tgwork) (`@tgwork`) | Чат | Профильный чат по Telegram-экосистеме (тег `#ищу`): боты, автоматизация, парсинг каналов |
| 10 | **DIGITAL Tender / freelance** | [t.me/digitaltender](https://t.me/digitaltender) (`@digitaltender`) | Канал | Тендеры, поиск подрядчиков и проектные заказы в digital и разработке |
| 11 | **Фриланс, удаленная работа, вакансии** | [t.me/FrWork3](https://t.me/FrWork3) (`@FrWork3`) | Канал | Фриланс-заказы и проекты, включая AI-инструменты и автоматизацию |
| 12 | **Фриланс Таверна Official** | [t.me/freelancetaverna](https://t.me/freelancetaverna) (`@freelancetaverna`) | Канал | Проектные и разовые задачи в digital и IT |
| 13 | **Дистанция** | [t.me/distantsiya](https://t.me/distantsiya) (`@distantsiya`) | Канал | Модерируемые фриланс-проекты и удалённые задачи (платное размещение отсекает спам) |

---

## 2. Проверенные рабочие RSS-ленты (5 лент)

Все ленты проверены HTTP-запросом, отдают статус `200 OK` и валидный RSS 2.0 XML со свежими заказами без капчи и авторизации.

| № | Название (`name`) | URL | Что приходит |
|---|-------------------|-----|--------------|
| 1 | **FL.ru — Программирование** | `https://www.fl.ru/rss/all.xml?category=5` | Разработка ботов, парсеров, скриптов, API-интеграций на Python и др. |
| 2 | **FL.ru — AI (искусственный интеллект)** | `https://www.fl.ru/rss/all.xml?category=31` | Заказы на AI-ботов, LLM-интеграции, нейросети и AI-автоматизацию |
| 3 | **FL.ru — Автоматизация бизнеса** | `https://www.fl.ru/rss/all.xml?category=41` | Связки CRM, Google Sheets, Notion, n8n/Make, скрипты автоматизации |
| 4 | **FL.ru — Мессенджеры** | `https://www.fl.ru/rss/all.xml?category=34` | Целевые заказы по Telegram-ботам и мессенджерам |
| 5 | **Freelancehunt — Открытые проекты** | `https://freelancehunt.com/projects.rss` | Общая лента свежих проектов (много заказов на Telegram-ботов, Python и парсинг) |

---

## 3. Проверенные, но не включённые RSS-биржи

Для прозрачности — почему популярных бирж ниже нет в `config.json`:

- **Хабр Фриланс** (`https://freelance.habr.com/rss/tasks`) — сервис закрылся навсегда (URL отдаёт HTML-страницу с заголовком «Сервис Хабр Фриланс закрылся навсегда»).
- **Weblancer** (`https://www.weblancer.net/rss/projects/`) — возвращает `HTTP 403 Forbidden`.
- **Freelance.ru** (`https://freelance.ru/rss/index.xml`, `/projects.xml`) — возвращает `HTTP 410 Gone` (RSS отключён).
- **Pchel.net** (`https://pchel.net/rss/jobs/`) — возвращает пустую RSS-ленту без заказов.
- **FreelanceJob.ru** (`https://www.freelancejob.ru/rss.php`) — отдаёт невалидный XML (`windows-1251` с необъявленными HTML-сущностями вроде `&laquo;`) и минимальный поток IT-заказов.
