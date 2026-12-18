# Tg-bot git report

Telegram-бот для аналитики прогресса GitHub-проектов: LLM-отчёты по коду изменений, прогноз по issues и графики.

Вторая лабораторная по Python (ВШЭ НН, 2 курс).

## Возможности
- `/report` — отчёт за неделю: LLM читает diff коммитов и пишет, что реально сделано, что в работе, какие риски и на чём сфокусироваться. К отчёту прилагаются графики активности и burndown.
- `/forecast` — когда команда закроет открытые issues: Монте-Карло по недельной скорости и burndown с интервалом прогноза.
- `/changelog` — готовый `CHANGELOG.md` за период.
- `/note` — работа, которой нет в git (тоже попадает в отчёт).
- `/subscribe` — автоотчёт раз в неделю.
- Если LLM недоступна, отчёт собирается по шаблону.

## Архитектура
```
Telegram ─► handlers.py ─┬─► report.py ──► llm.py ──► OpenAI-совместимый API (Ollama / OpenRouter / …)
                         ├─► analytics.py ─► forecast.py (Монте-Карло)
                         ├─► github_client.py ──► GitHub REST API
                         ├─► charts.py     (matplotlib → PNG)
                         ├─► scheduler.py  (APScheduler: автоотчёт)
                         └─► db.py         (SQLite: репозитории, заметки, подписки)
```

## Запуск
**PowerShell**, в папке проекта:
```
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```
Заполни `.env` (как минимум `BOT_TOKEN`) и запусти:
```
python -m bot
```
