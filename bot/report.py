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
from bot.github_client import GitHubClient, GitHubError, collect_activity, collect_branch
from bot.llm import LLM, LLMError
from bot.metrics import format_hours, pr_stats, silent_authors
from bot.models import BranchActivity, Commit, RepoActivity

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
🔄 В работе — открытые PR, начатое но не законченное
🌿 Ветки — работа в branches_unmerged, которая ещё не попала в основную ветку
🔀 Pull requests — сколько смержено и сколько в среднем ждали мержа (pull_requests)
🔮 Прогноз — сколько issues открыто, тает бэклог или растёт, когда закроем (даты из forecast; если дат нет — значит при текущем темпе не закроем)
👥 Вклад участников
⚠️ Риски — зависшие PR (stuck), пропавшие участники (inactive_members), мало активности, растёт число открытых issues
🎯 Фокус на следующую неделю — 2–3 конкретных пункта
Если раздела нет в данных — пропусти его."""

SUMMARY_SYSTEM = """Ты аналитик и пишешь сводный еженедельный отчёт по нескольким репозиториям команды в Telegram.
Пиши по-русски, коротко. Используй ТОЛЬКО переданные данные, цифры не пересчитывай.
Формат: обычный текст без Markdown, заголовки с эмодзи, пункты через «•».
Разделы:
📊 Общий итог — 1–2 предложения про все проекты вместе
📁 По репозиториям — по 1–2 строки на каждый: что сделано и в каком он состоянии
⚠️ Риски — где мало активности, зависшие PR, пропавшие участники
🎯 Фокус на следующую неделю — 2–3 пункта
Если раздела нет в данных — пропусти его."""

BRANCH_SYSTEM = """Ты опытный разработчик и пишешь отчёт по одной ветке репозитория для команды в Telegram.
Пиши по-русски, коротко. Используй ТОЛЬКО переданные данные, цифры не пересчитывай.
Формат: обычный текст без Markdown, заголовки с эмодзи, пункты через «•».
Разделы:
🌿 Ветка — 1–2 предложения: что за работа ведётся в ветке
✅ Что сделано — по смыслу изменений из commit_summaries
📂 Главные изменения — самые важные файлы из files_changed и что в них
🔀 Состояние — насколько впереди и позади основной ветки, есть ли PR и в каком он статусе
👥 Кто работал
⚠️ Риски — сильно отстаёт от основной (возможны конфликты), давно без коммитов, нет PR, PR висит
🎯 Что дальше — готова ли к мержу, что сделать перед мержем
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
                return None  # 1 сломанный коммит не роняет весь отчёт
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
        **activity_extras(act),
    }
    if fr and fr.forecast and fr.forecast.remaining > 0:
        f = fr.forecast
        ctx["forecast"] = {
            "open_issues": f.remaining,
            "backlog_change_per_week": round(f.net_per_week, 1),  #минус = тает, плюс = растёт
            "chance_to_close_all_in_year": f"{f.close_chance:.0%}",
            "open_in_4_weeks": f"~{f.open_after(4, 50)} (от {f.open_after(4, 10)} до {f.open_after(4, 90)})",
        }
        if f.close_chance >= 0.5:
            ctx["forecast"].update({name: (f"{d:%d.%m.%Y}" if (d := f.percentile_date(q)) else "больше года")
                                    for name, q in [("median_date", 50), ("date_80_percent", 80)]})
    return ctx


def activity_extras(act: RepoActivity) -> dict:
    #общее для обычного и сводного отчёта
    prs = pr_stats(act)
    extras = {
        "pull_requests": {
            "merged": prs.merged,
            "median_time_to_merge": format_hours(prs.median_merge_hours) if prs.median_merge_hours else None,
            "stuck": [f"{t} — висит {d} дн." for t, d in prs.stuck],
        },
        "inactive_members": [f"{s.author} — {s.commits_before} коммитов за 4 недели, но уже {s.days_silent} дн. ничего"
                             for s in silent_authors(act.recent_commits, act.until)],
    }
    if act.unmerged:
        extras["branches_unmerged"] = act.unmerged_by_branch
        extras["branch_commit_titles"] = [f"[{c.branch}] {c.author}: {c.title}" for c in act.unmerged[:20]]
    return extras


def fallback_extras(ctx: dict) -> list[str]:
    lines = []
    if ctx.get("branches_unmerged"):
        lines += ["", "🌿 Ещё не в основной ветке"] + [f"• {b} — коммитов: {n}"
                                                        for b, n in ctx["branches_unmerged"].items()]
    pr = ctx["pull_requests"]
    if pr["merged"] or pr["stuck"]:
        lines += ["", "🔀 Pull requests", f"• Смержено: {pr['merged']}"]
        if pr["median_time_to_merge"]:
            lines.append(f"• Ждали мержа (медиана): {pr['median_time_to_merge']}")
    risks = [f"Завис PR: {t}" for t in pr["stuck"]] + [f"Пропал: {m}" for m in ctx["inactive_members"]]
    if risks:
        lines += ["", "⚠️ Риски"] + [f"• {r}" for r in risks]
    return lines


TEMPLATE_NOTE = "ℹ️ LLM не подключена — отчёт собран по шаблону."
SLOW_NOTE = "ℹ️ LLM отвечала слишком долго — отчёт собран по шаблону."


def fallback_report(ctx: dict, note: str = TEMPLATE_NOTE) -> str:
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
        if "median_date" in f:
            lines += ["", f"🔮 Открыто issues: {f['open_issues']}, закроем к {f['median_date']} "
                          f"(с вероятностью 80% — к {f['date_80_percent']})"]
        else:
            lines += ["", f"🔮 Открыто issues: {f['open_issues']}, бэклог растёт на ~{f['backlog_change_per_week']} "
                          f"в неделю, шанс закрыть всё за год {f['chance_to_close_all_in_year']}"]
    if m["commits_by_author"]:
        lines += ["", "👥 Вклад"] + [f"• {a}: {n}" for a, n in m["commits_by_author"].items()]
    lines += fallback_extras(ctx)
    if ctx["notes"]:
        lines += ["", "📝 Заметки"] + [f"• {n}" for n in ctx["notes"]]
    lines += ["", note]
    return "\n".join(lines)


@dataclass
class Report:
    text: str
    charts: list[tuple[str, bytes]]   #имя файла и сама картинка PNG
    used_llm: bool


async def build_full_report(gh: GitHubClient, llm: LLM, storage: Storage, repo: str,
                            days: int, chat_id: int, progress: dict | None = None) -> Report:
    #весь отчёт целиком: данные, прогноз, заметки, LLM, графики
    #в progress кладём шаблон, как только есть данные (для кнопки «шаблон»)
    act = await collect_activity(gh, repo, days)
    try:
        fr = await build_forecast(gh, repo)
    except GitHubError:
        fr = None  #без прогноза отчёт всё равно полезен
    notes = storage.get_notes(chat_id, since=act.since)

    charts = [("activity.png", activity_chart(act.commits, act.since, act.until, repo))]
    if fr and fr.forecast and fr.forecast.remaining > 0:
        charts.append(("burndown.png", burndown_chart(fr.history, fr.forecast, repo)))
    if progress is not None:
        progress["text"] = fallback_report(build_context(act, fr, notes, []), SLOW_NOTE)
        progress["charts"] = charts

    summaries = await summarize_commits(gh, llm, repo, act.commits) if llm.enabled else []
    ctx = build_context(act, fr, notes, summaries)
    text, used_llm = await ask_llm(llm, REPORT_SYSTEM, ctx)
    return Report(text or fallback_report(ctx), charts, used_llm)


async def ask_llm(llm: LLM, system: str, ctx: dict) -> tuple[str | None, bool]:
    #None — LLM нет или упала
    if not llm.enabled:
        return None, False
    try:
        data = json.dumps(ctx, ensure_ascii=False, indent=1, default=str)
        return await llm.complete(system, data, max_tokens=1500), True
    except LLMError:
        return None, False


async def build_summary_report(gh: GitHubClient, llm: LLM, storage: Storage, repos: list[str],
                               days: int, chat_id: int, progress: dict | None = None) -> Report:
    #сводный отчёт (/report all)
    #без прогноза и diff, иначе долго
    acts = await asyncio.gather(*(collect_activity(gh, r, days) for r in repos), return_exceptions=True)
    ok = [a for a in acts if isinstance(a, RepoActivity)]
    failed = [f"{r}: {a}" for r, a in zip(repos, acts) if not isinstance(a, RepoActivity)]
    if not ok:
        raise GitHubError("Не удалось собрать данные ни по одному репозиторию\n" + "\n".join(failed))

    since, until = ok[0].since, ok[0].until
    ctx = {
        "period": f"{since:%d.%m.%Y} – {until:%d.%m.%Y}",
        "repos": [{"repo": a.repo, **build_context(a, None, [], [])["metrics"], **activity_extras(a)} for a in ok],
        "failed_repos": failed,
        "notes": [f"{n['author']}: {n['text']}" for n in storage.get_notes(chat_id, since=since)],
    }
    all_commits = [c for a in ok for c in a.commits]
    #по объекту, а не по sha (у форков sha одинаковые)
    repo_of = {id(c): a.repo for a in ok for c in a.commits}
    charts = [("activity_all.png", activity_chart(all_commits, since, until, "все репозитории",
                                                  key=lambda c: repo_of[id(c)].split("/")[-1]))]
    if progress is not None:
        progress["text"] = fallback_summary(ctx, SLOW_NOTE)
        progress["charts"] = charts

    text, used_llm = await ask_llm(llm, SUMMARY_SYSTEM, ctx)
    return Report(text or fallback_summary(ctx), charts, used_llm)


def branch_context(ba: BranchActivity, notes: list[dict], summaries: list[dict]) -> dict:
    last = ba.last_commit
    files = sorted(ba.files, key=lambda f: -(f.additions + f.deletions))
    ctx = {
        "repo": ba.repo,
        "branch": ba.branch,
        "default_branch": ba.default_branch,
        "is_default_branch": ba.is_default,
        "period": f"{ba.since:%d.%m.%Y} – {ba.until:%d.%m.%Y}",
        "commits_in_period": len(ba.commits),
        "ahead_by": ba.ahead_by,
        "behind_by": ba.behind_by,
        "days_since_last_commit": (ba.until - last).days if last else None,
        "authors": ba.authors,
        "commit_titles": [f"{c.author}: {c.title}" for c in (ba.ahead or ba.commits)[:30]],
        "files_changed": [f"{f.filename} ({f.status}, +{f.additions} −{f.deletions})" for f in files[:20]],
        "files_total": len(ba.files),
        "commit_summaries": summaries,
        "notes": [f"{n['author']}: {n['text']}" for n in notes],
    }
    if ba.pr:
        p = ba.pr
        status = "смержен" if p.merged_at else "открыт" if p.state == "open" else "закрыт без мержа"
        ctx["pull_request"] = {"title": p.title, "status": status,
                               "days_open": (ba.until - p.created_at).days, "url": p.url}
    return ctx


def fallback_branch(ctx: dict, note: str = TEMPLATE_NOTE) -> str:
    lines = [f"🌿 Ветка {ctx['branch']} в {ctx['repo']}", f"🗓 {ctx['period']}", ""]
    if ctx["is_default_branch"]:
        lines.append(f"Это основная ветка. Коммитов за период: {ctx['commits_in_period']}")
    elif ctx["ahead_by"] == 0:
        lines.append(f"Своих коммитов нет — всё уже есть в {ctx['default_branch']}")
    else:
        lines.append(f"Коммитов впереди {ctx['default_branch']}: {ctx['ahead_by']}, позади: {ctx['behind_by']}")
        lines.append(f"Своих коммитов за период: {ctx['commits_in_period']}")
    if ctx["days_since_last_commit"] is not None:
        lines.append(f"Последний коммит: {ctx['days_since_last_commit']} дн. назад")

    pr = ctx.get("pull_request")
    if pr:
        lines += ["", f"🔀 PR «{pr['title']}» — {pr['status']}, {pr['days_open']} дн."]
    elif not ctx["is_default_branch"] and ctx["ahead_by"]:
        lines += ["", "🔀 PR из этой ветки нет"]
    if ctx["commit_titles"]:
        lines += ["", "🕑 Коммиты"] + [f"• {t}" for t in ctx["commit_titles"][:10]]
    if ctx["files_changed"]:
        more = ctx["files_total"] - len(ctx["files_changed"])
        lines += ["", f"📂 Изменённые файлы ({ctx['files_total']})"] + [f"• {f}" for f in ctx["files_changed"][:10]]
        if more > 0:
            lines.append(f"• …и ещё {more}")
    if ctx["authors"]:
        lines += ["", "👥 Кто работал"] + [f"• {a}: {n}" for a, n in ctx["authors"].items()]

    risks = []
    if ctx["behind_by"] >= 10:
        risks.append(f"сильно отстаёт от {ctx['default_branch']} (коммитов позади: {ctx['behind_by']}) — возможны конфликты")
    if (ctx["days_since_last_commit"] or 0) > 14 and ctx["ahead_by"]:
        risks.append("в ветке больше двух недель нет коммитов — возможно, работа заброшена")
    if pr and pr["status"] == "открыт" and pr["days_open"] > 7:
        risks.append(f"PR висит уже {pr['days_open']} дн.")
    if risks:
        lines += ["", "⚠️ Риски"] + [f"• {r}" for r in risks]
    lines += ["", note]
    return "\n".join(lines)


async def build_branch_report(gh: GitHubClient, llm: LLM, storage: Storage, repo: str, branch: str,
                              days: int, chat_id: int, progress: dict | None = None) -> Report:
    ba = await collect_branch(gh, repo, branch, days)
    notes = storage.get_notes(chat_id, since=ba.since)
    charts = []
    if ba.commits:
        charts.append(("activity_branch.png",
                       activity_chart(ba.commits, ba.since, ba.until, f"{repo} · {branch}")))
    if progress is not None:
        progress["text"] = fallback_branch(branch_context(ba, notes, []), SLOW_NOTE)
        progress["charts"] = charts

    #LLM читает только то, чего нет в основной
    summaries = await summarize_commits(gh, llm, repo, ba.ahead or ba.commits) if llm.enabled else []
    ctx = branch_context(ba, notes, summaries)
    text, used_llm = await ask_llm(llm, BRANCH_SYSTEM, ctx)
    return Report(text or fallback_branch(ctx), charts, used_llm)


def fallback_summary(ctx: dict, note: str = TEMPLATE_NOTE) -> str:
    lines = [f"📊 Сводный отчёт по {len(ctx['repos'])} репозиториям", f"🗓 {ctx['period']}"]
    for r in ctx["repos"]:
        branches = sum(r.get("branches_unmerged", {}).values())
        lines += ["", f"📁 {r['repo']}",
                  f"• Коммитов: {r['commits']}, активных дней: {r['active_days']}",
                  f"• Issues закрыто: {len(r['issues_closed'])}, PR смержено: {r['pull_requests']['merged']}"]
        if branches:
            lines.append(f"• Ещё не смержено из других веток коммитов: {branches}")
        lines += [f"• ⚠️ Завис PR: {t}" for t in r["pull_requests"]["stuck"]]
        lines += [f"• ⚠️ Пропал: {m}" for m in r["inactive_members"]]
    if ctx["failed_repos"]:
        lines += ["", "❌ Не удалось собрать"] + [f"• {f}" for f in ctx["failed_repos"]]
    if ctx["notes"]:
        lines += ["", "📝 Заметки"] + [f"• {n}" for n in ctx["notes"]]
    lines += ["", note]
    return "\n".join(lines)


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
