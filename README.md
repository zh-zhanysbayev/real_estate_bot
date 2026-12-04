# SaaS Real Estate Bot (Multi-Agent Architecture)

Telegram-бот для мониторинга недвижимости: собирает объявления, проверяет их двумя LLM-агентами
(фото и логика), считает выгодность цены кодом и присылает карточки в Telegram.

## Архитектура

Pipeline: **Scraper → Vision Agent (Google Gemini) → Logic Agent (Google Gemini) → Telegram Manager**

```
agents/scraper.py   Сканер: тестовые объявления -> data/raw_listings.json
agents/analyst.py   Vision Agent + Logic Agent -> data/filtered_listings.json
agents/manager.py   Куратор (aiogram 3): карточки, /settings, /text_search, /show, избранное, отказы
main.py             Бот + планировщик (APScheduler), конвейер раз в N часов
core/               llm.py (клиенты и разбор ответов), pricing.py, preferences.py, checklist.py, ...
prompts/            Все промпты (код и промпты разделены)
config/models.json  Модель и провайдер для каждой роли и категории
```

Полная документация: см. `prompts/` и `core/`.

Модели и провайдеры меняются только в `config/models.json` (openai SDK, у каждого провайдера свой `base_url`):

| Роль | Провайдер | Модель |
|---|---|---|
| Vision Agent (`vision`) | Google | `gemini-3.5-flash-lite` |
| Logic Agent (`analyst`) | Google | `gemini-3.5-flash-lite` |
| Разбор запроса `/text_search` (`search`) | Google | `gemini-3.5-flash-lite`; если за 25 с не ответила, `gemini-3.5-flash` |
| Контролёр карточек (`checker`) | OpenRouter | `nvidia/nemotron-3.5-super-vl:free` |

## Реализация требований ДЗ 8-12

| ДЗ | Задание | Как реализовано | Как проверено |
|---|---|---|---|
| 8 | System Prompt | `prompts/system_base.md` (роль риелтора-аналитика и жёсткий запрет выдумывать данные) + 5 файлов категорий `prompts/categories/*.md` (квартира, дом, участок, коммерция, гараж), которые добавляют правила своей категории | В тестовых объявлениях часть данных намеренно не указана (категория земель у участка, аренда у коммерции, площадь у квартиры): модель обязана писать «не указано» и отмечать это во flags |
| 9 | Few-shot + JSON, парсинг свободного текста | `prompts/logic_agent.md`: три примера в теге `<примеры>` (включая вежливый отказ, когда ответа нет в данных) и JSON-схема ответа. Команда `/text_search`: свободный текст -> LLM -> JSON `{city, rooms, price_max, balcony}` (`prompts/text_search.md`, `core/search_query.py`) -> `user_preferences.txt` -> поиск | `LogicAgent.parse_response` в `agents/analyst.py` отбрасывает невалидный JSON, рейтинг вне 1-10 и неверные типы полей (один повторный запрос, затем объявление пропускается); `params_from_json` отбрасывает поля неверного типа, а при пустом результате ничего не сохраняет |
| 10 | Reasoning и его логирование | Промпт требует `<размышление>` перед `<json>`; `log_reasoning` в `agents/analyst.py` печатает рассуждения в консоль блоком `=== REASONING [id] ===` | `extract_json_object` (`core/llm.py`) берёт только содержимое `<json>`: рассуждения видны в консоли, но не попадают ни в данные, ни в карточку. Лимит ответа `MAX_TOKENS = 8000`, потому что бесплатные reasoning-модели тратят токены на рассуждение |
| 11 | Условный Reasoning | Рассуждение требуется там, где нужен анализ: Logic Agent, разбор `/text_search`, контролёр карточек. Vision Agent работает без рассуждения (только JSON). Приветствие `/start` не обращается к LLM | [comparison.md](comparison.md): 3 сложных запроса с рассуждением и без, время и точность. Замеры сделаны на Gemini, а не на OpenRouter (см. сноску под таблицей) |
| 12 | Скилл-проверяльщик | `prompts/skill_checklist.md` (8 пунктов) + `core/checklist.py`. Отдельный репозиторий со скиллом для проверки текста по фактам: [checklist](https://github.com/zh-zhanysbayev/checklist) | Отдельный вызов LLM проверяет готовую карточку перед отправкой (цена, город, числа выгодности, выдуманные факты, мусор в тексте); карточка, не прошедшая проверку, не отправляется. Если сам контролёр недоступен, карточка отправляется без проверки |

**Сноска к ДЗ 11.** В задании предлагалась бесплатная модель OpenRouter, но в ходе разработки бесплатные модели
(Nemotron, Gemma) давали ошибки 429, таймауты и обрезанные ответы. Поэтому замеры reasoning проведены на
`gemini-3.5-flash-lite` (Google AI Studio); подробнее в начале [comparison.md](comparison.md).

Трудные кейсы с ответами «до» и «после» и фрагментами reasoning: [test_cases.md](test_cases.md).

## Мультиагентность (сверх ДЗ)

- **Сканер** (`agents/scraper.py`): сейчас генерирует 8 тестовых объявлений (разные категории и города, намеренно
  «подвохи»). Загрузчик страниц на Playwright (`fetch_page_html`) готов, парсеры площадок и Instagram не написаны.
- **Vision Agent** (Gemini): видит только фото и возвращает JSON `{layout, visual_material, condition}`:
  планировка, материал дома, состояние ремонта. Фото читается из `data/images/` (или скачивается по ссылке)
  и отправляется в base64.
- **Logic Agent** (Gemini): не видит фото, получает текст, предпочтения пользователя и отчёт Vision Agent,
  сверяет их и ставит `rating`, `deal_reason`, `deal_group`, `flags`.
- **Куратор** (aiogram): карточки с кнопками «В избранное» и «Отклонить», анкета `/settings`,
  запоминает причины отказов.

## Ключевые фичи

- **Защита от галлюцинаций:** сверка текста и фото. Объявление «кирпичный дом» с фото панельного дома получает
  низкий рейтинг и флаг «Фильтр: Кирпич. Фото: Панель». Недостающие данные не додумываются.
- **Математика в коде:** скидку к средней цене и статус («Супер-цена», «Хорошая», «Рыночная», «Дорого») считает
  Python (`core/pricing.py`), а не LLM; модель получает готовое число и объясняет только причину скидки.
- **Обучение на отказах:** причины отказов дописываются в `data/user_preferences.txt` и учитываются
  Logic Agent. Если отклонена карточка не той категории, бот отвечает, что такого больше не пришлёт.
- **Группировка:** `standard` / `monitoring` / `reject`. Квартира, идеальная по всем параметрам, кроме более
  старого года постройки, получает пометку «ТРЕБУЕТ МОНИТОРИНГА»; нарушения из списка «не допускается»
  (совмещённый балкон, электроплита, кухня-студия) дают рейтинг 1 и отсев.
- **Фильтр выдачи по категории:** `/show` и рассылка присылают только категорию из последней строки
  критериев в `user_preferences.txt`.
- **Поиск своими словами:** `/text_search` («двушка в Алматы до 40 млн с балконом»); цену, город и комнаты
  после этого сверяет код. Посторонние просьбы получают отказ, противоречивые условия — просьбу уточнить,
  а пустая выдача — объяснение (в том числе минимальную цену из базы).
- **Мультигород и 2ГИС:** город выбирается в `/settings`, в карточке есть ссылка на карту.
- **Отчёт по рынку:** `/show` начинается со сводки и топ-3 выгодных предложений.

## Запуск

Нужны Python 3.11+ и ключи: бот Telegram, OpenRouter, Google AI Studio.

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\playwright install chromium   # нужен только для будущих парсеров сайтов
Copy-Item .env.example .env                   # и вписать ключи
```

Переменные в `.env` (имена должны совпадать с `api_key_env` в `config/models.json`):

```
TELEGRAM_BOT_TOKEN=...
OPENROUTER_API_KEY=...
GOOGLE_API_KEY=...
DEEPSEEK_API_KEY=...     # не используется текущей конфигурацией
```

Запуск по шагам:

```powershell
.\.venv\Scripts\python -m agents.scraper     # 1. сохранит объявления в data/raw_listings.json
.\.venv\Scripts\python -m agents.analyst     # 2. Vision + Logic -> data/filtered_listings.json
.\.venv\Scripts\python main.py               # 3. бот + планировщик (конвейер каждые 6 часов)
```

Или бот с немедленным прогоном конвейера: `python main.py --now`.

В Telegram: `/start` (подписка), `/settings` (что искать),
`/text_search` (описать поиск своими словами), `/show` (показать новые карточки).
Настройки порога рейтинга и интервала: `config/settings.json`.

## Лицензии фотографий

Фото в `data/images/` взяты с Wikimedia Commons (уменьшенные копии шириной 960 px) и используются как тестовые
данные; объявления с ними вымышлены и к этим домам отношения не имеют.

| Файл | Оригинал | Автор | Лицензия |
|---|---|---|---|
| `panel_tallinn.jpg` | [Tööstuse Street (Tallinn), plattenbau (2020-05-06)](https://commons.wikimedia.org/wiki/File:T%C3%B6%C3%B6stuse_Street_(Tallinn),_plattenbau_(2020-05-06).jpg) | Teet Koitjärv | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0) |
| `brick_bellevue_front.jpg` | [Bellevue Apartment Building, Madison, WI (52745464310)](https://commons.wikimedia.org/wiki/File:Bellevue_Apartment_Building,_Wilson_Street_and_Pinckney_Street,_Madison,_WI_(52745464310).jpg) | Warren LeMay | [CC BY-SA 2.0](https://creativecommons.org/licenses/by-sa/2.0) |
| `brick_bellevue_side.jpg` | [Bellevue Apartment Building, Madison, WI (52744531787)](https://commons.wikimedia.org/wiki/File:Bellevue_Apartment_Building,_Wilson_Street_and_Pinckney_Street,_Madison,_WI_(52744531787).jpg) | Warren LeMay | [CC BY-SA 2.0](https://creativecommons.org/licenses/by-sa/2.0) |

## Известные ограничения (для будущего SaaS)

- Один `user_preferences.txt` на всех: для нескольких пользователей нужна БД и предпочтения по чатам.
- Нет биллинга, дашборда и личного кабинета.
- Тестовые данные вместо реального парсинга площадок (например, Крыши).
- Бесплатные тарифы моделей имеют лимиты (429); пустой или битый ответ Logic Agent повторяется один раз,
  затем объявление пропускается.
- Район города не фильтруется: в объявлениях нет такого поля.
- Автоматических тестов в репозитории нет: проверки делались прогонами на тестовых данных.

## Доказательства работы (Скриншоты)

### 1. Логи рассуждений (Reasoning)

![Логи](screenshots/01_reasoning_log.jpg)

### 2. Карточки в Telegram

![Карточки](screenshots/02_telegram_cards.jpg)

### 3. Проверяльщик (Checklist)

![Чеклист](screenshots/03_checklist_table.jpg)
