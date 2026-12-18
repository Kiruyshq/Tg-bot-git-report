#отчёт и changelog
#
# как LLM читает код (схема map-reduce):
#   map — каждый коммит отдельно, LLM пересказывает его diff в нескольких предложениях
#   reduce — все пересказы + цифры + прогноз + заметки, и из этого LLM пишет итоговый отчёт
# так даже большой объём кода влезает в контекст модели
import asyncio
import json
import re
from dataclasses import dataclass

from bot.analytics import ForecastResult, build_forecast
from bot.charts import activity_chart, burndown_chart
from bot.db import Storage
from bot.github_client import GitHubClient, GitHubError, collect_activity
from bot.llm import LLM, LLMError
from bot.models import Commit, RepoActivity

#файлы которые LLM читать бессмысленно: сгенерированные, картинки, данные
IGNORED_FILES = re.compile(
    r"(\.lock$|lock\.json$|\.ipynb$|\.(png|jpe?g|gif|svg|ico|pdf|zip|csv|parquet|db)$"
    r"|(^|/)(dist|build|node_modules|vendor|\.venv)/|\.min\.(js|css)$)",
    re.IGNORECASE,
)
MAX_PATCH_PER_FILE = 2500   #символов на файл
MAX_PATCH_PER_COMMIT = 6000  #символов на коммит
MAX_COMMITS_FOR_DIFF = 12   #сколько последних коммитов читает LLM

DIFF_SYSTEM = ("Ты опытный разработчик и делаешь краткое ревью коммита. По diff опиши по-русски в 1–2 "
               "предложениях, что реально изменилось в поведении программы. Не пересказывай построчно, "
               "не выдумывай того, чего нет в diff.")

REPORT_SYSTEM = """Ты аналитик учебного проекта и пишешь еженедельный отчёт для команды в Telegram.
Пиши по-русски, коротко и по делу. Используй ТОЛЬКО факты из переданных данных, ничего не выдумывай.
Все цифры бери из metrics и forecast как есть, не пересчитывай их сам.
Формат: обычный текст без Markdown (без **, #, таблиц), заголовки разделов с эмодзи, пункты через «•».
Разделы:
📊 Итог недели — 1–2 предложения
✅ Сделано — по смыслу изменений из commit_summaries, а не по заголовкам коммитов
🔄 В работе — открытые PR и начатое, но не законченное
🔮 Прогноз — сколько issues открыто и когда их закроем, даты из forecast
👥 Вклад участников
⚠️ Риски — мало активности, растёт число открытых issues, кто-то не участвовал
🎯 Фокус на следующую неделю — 2–3 конкретных пункта
Если раздела нет в данных — пропусти его."""

CHANGELOG_SYSTEM = """Составь CHANGELOG в формате Markdown по списку коммитов.
Сгруппируй по разделам: ## Новое, ## Исправления, ## Улучшения и рефакторинг, ## Документация и тесты.
Пиши по-русски, понятно для человека, объединяй мелкие однотипные коммиты в один пункт.
Не выдумывай изменений, которых нет в списке. Пустые разделы не выводи."""


def build_diff_text(commit: Commit) -> str:
    #склеиваем diff по файлам, мусор выкидываем, длинное обрезаем
    parts, total = [], 0
    for f in commit.files:
        if IGNORED_FILES.search(f.filename) or not f.patch:
            continue
        chunk = f"--- {f.filename} (+{f.additions} −{f.deletions})\n{f.patch[:MAX_PATCH_PER_FILE]}"
        if total + len(chunk) > MAX_PATCH_PER_COMMIT:
            parts.append(f"... и ещё изменения в {f.filename}")
            continue
        parts.append(chunk)
        total += len(chunk)
    return "\n\n".join(parts)


async def summarize_commits(gh: GitHubClient, llm: LLM, repo: str, commits: list[Commit]) -> list[dict]:
    #шаг map: пересказ каждого коммита
    #идём параллельно, но не больше 4 запросов разом, чтобы не упереться в лимиты!!
    selected = [c for c in commits if not c.title.lower().startswith("merge")][:MAX_COMMITS_FOR_DIFF]
    sem = asyncio.Semaphore(4)

    async def one(c: Commit) -> dict | None:
        async with sem:
            try:
                detail = await gh.get_commit_detail(repo, c.sha)
                diff = build_diff_text(detail)
                if not diff:
                    return None
                summary = await llm.complete(DIFF_SYSTEM, f"Коммит: {c.title}\n\n{diff}", max_tokens=200)
            except (GitHubError, LLMError):
                return None  # один сломанный коммит не роняет весь отчёт
            return {"sha": c.short_sha, "author": c.author, "title": c.title, "summary": summary,
                    "lines": f"+{detail.additions} −{detail.deletions}"}

    results = await asyncio.gather(*(one(c) for c in selected))
    return [r for r in results if r]


def build_context(act: RepoActivity, fr: ForecastResult | None, notes: list[dict],
                  summaries: list[dict]) -> dict:
    #все факты для LLM в одном JSON
    active_days = len({c.date.date() for c in act.commits})
    ctx = {
        "repo": act.repo,
        "period": f"{act.since:%d.%m.%Y} – {act.until:%d.%m.%Y}",
        "metrics": {
            "commits": len(act.commits),
            "active_days": f"{active_days} из {(act.until - act.since).days}",
            "commits_by_author": act.authors,
            "issues_closed": [i.title for i in act.issues_closed],
            "issues_opened": [i.title for i in act.issues_opened],
            "prs_merged": [p.title for p in act.prs_merged],
            "prs_open": [p.title for p in act.pulls if p.state == "open"],
        },
        "commit_titles": [f"{c.author}: {c.title}" for c in act.commits[:40]],
        "commit_summaries": summaries,
        "notes": [f"{n['author']}: {n['text']}" for n in notes],
    }
    if fr and fr.forecast and fr.forecast.remaining > 0:
        f = fr.forecast
        ctx["forecast"] = {
            "open_issues": f.remaining,
            **{name: (f"{d:%d.%m.%Y}" if (d := f.percentile_date(q)) else "больше 2 лет")
               for name, q in [("median_date", 50), ("date_80_percent", 80), ("date_95_percent", 95)]},
        }
    return ctx


def fallback_report(ctx: dict) -> str:
    #отчёт по шаблону без LLM, чтобы бот был полезен даже когда LLM недоступна
    m = ctx["metrics"]
    lines = [f"📊 Отчёт: {ctx['repo']}", f"🗓 {ctx['period']}", "",
             f"Коммитов: {m['commits']}, активных дней: {m['active_days']}"]
    if m["issues_closed"] or m["prs_merged"]:
        lines += ["", "✅ Закрыто"] + [f"• {t}" for t in m["issues_closed"] + m["prs_merged"]]
    if ctx["commit_titles"]:
        lines += ["", "🕑 Коммиты"] + [f"• {t}" for t in ctx["commit_titles"][:10]]
    if ctx.get("forecast"):
        f = ctx["forecast"]
        lines += ["", f"🔮 Открыто issues: {f['open_issues']}, закроем к {f['median_date']} "
                      f"(с вероятностью 80% — к {f['date_80_percent']})"]
    if m["commits_by_author"]:
        lines += ["", "👥 Вклад"] + [f"• {a}: {n}" for a, n in m["commits_by_author"].items()]
    if ctx["notes"]:
        lines += ["", "📝 Заметки"] + [f"• {n}" for n in ctx["notes"]]
    lines += ["", "ℹ️ LLM не подключена — отчёт собран по шаблону."]
    return "\n".join(lines)


@dataclass
class Report:
    text: str
    charts: list[tuple[str, bytes]]   #имя файла и сама картинка PNG
    used_llm: bool


async def build_full_report(gh: GitHubClient, llm: LLM, storage: Storage, repo: str,
                            days: int, chat_id: int) -> Report:
    #весь отчёт целиком: данные, прогноз, заметки, LLM, графики
    act = await collect_activity(gh, repo, days)
    try:
        fr = await build_forecast(gh, repo)
    except GitHubError:
        fr = None  #без прогноза отчёт всё равно полезен
    notes = storage.get_notes(chat_id, since=act.since)
    summaries = await summarize_commits(gh, llm, repo, act.commits) if llm.enabled else []
    ctx = build_context(act, fr, notes, summaries)

    text, used_llm = None, False
    if llm.enabled:
        try:
            data = json.dumps(ctx, ensure_ascii=False, indent=1, default=str)
            text, used_llm = await llm.complete(REPORT_SYSTEM, data, max_tokens=1500), True
        except LLMError:
            pass  #исп шаблон ниже
    if not text:
        text = fallback_report(ctx)

    charts = [("activity.png", activity_chart(act.commits, act.since, act.until, repo))]
    if fr and fr.forecast and fr.forecast.remaining > 0:
        charts.append(("burndown.png", burndown_chart(fr.history, fr.forecast, repo)))
    return Report(text, charts, used_llm)


async def make_changelog(llm: LLM, commits: list[Commit], title: str) -> str:
    if llm.enabled and commits:
        listing = "\n".join(f"{c.title} ({c.short_sha}, {c.author})" for c in commits[:150])
        try:
            return f"# {title}\n\n{await llm.complete(CHANGELOG_SYSTEM, listing, max_tokens=1500)}\n"
        except LLMError:
            pass
    #без LLM просто список коммитов
    return f"# {title}\n\n" + "\n".join(f"- {c.title} (`{c.short_sha}`, {c.author})" for c in commits) + "\n"


def split_message(text: str, limit: int = 4000) -> list[str]:
    #тг берёт не больше 4096 символов в сообщении, режем по строкам
    chunks, current = [], ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) > limit and current:
            chunks.append(current)
            current = ""
        current += line[:limit]
    if current:
        chunks.append(current)
    return chunks
