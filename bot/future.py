#предсказание темпа, планов и рисков (по всем активным веткам)
#всё считается по данным, кроме плана — его предполагает LLM, а сроки к нему по темпу
import asyncio
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from statistics import median

from bot.charts import tempo_chart
from bot.forecast import weekly_counts
from bot.github_client import GitHubClient, collect_unmerged
from bot.llm import LLM, LLMError
from bot.models import Commit, Issue, PullRequest

FUTURE_WEEKS = 8
DETAIL_COMMITS = 30     #каждый коммит = запрос к гиту
TODO_RE = re.compile(r"\b(TODO|FIXME|HACK|XXX)\b[:\s-]*(.*)", re.IGNORECASE)
#не считаем в «чаще всего меняются»
SKIP_FILES = re.compile(r"(\.lock$|lock\.json$|\.ipynb$"
                        r"|\.(png|jpe?g|gif|svg|ico|pdf|zip|csv|parquet|db|mp3|wav|md|txt|rst)$)", re.IGNORECASE)

FUTURE_SYSTEM = """Ты тимлид и по истории проекта предполагаешь, как он будет развиваться дальше.
Опирайся ТОЛЬКО на переданные данные: коммиты (в [скобках] — ветка, если не основная), открытые issues и PR,
ветки, TODO, файлы которые чаще всего меняются.
Не выдумывай фич, которых нет в данных. Пиши по-русски, коротко.
Ответь ТОЛЬКО JSON без пояснений, в таком виде:
{"now": "одно предложение: что сейчас в работе",
 "steps": [{"step": "что сделать (до 8 слов)", "why": "почему так думаешь (до 12 слов)", "commits": 5}],
 "abandoned": ["что похоже заброшено (до 10 слов)"]}
steps — 3–5 самых вероятных следующих шагов по порядку, commits — сколько коммитов это примерно займёт."""


@dataclass
class HotSpot:
    file: str
    changes: int
    authors: list[str]


@dataclass
class FutureData:
    repo: str
    description: str
    default_branch: str
    since: datetime
    weekly: list[int]
    commits: list[Commit]
    hot: list[HotSpot]
    bus_factor: int
    top_authors: list[str]
    todos: list[tuple[str, str]]
    open_issues: list[Issue]
    open_prs: list[PullRequest]
    unmerged: dict[str, int]
    median_merge_hours: float | None
    issues_closed_per_week: float
    plan: list[dict] = field(default_factory=list)

    @property
    def tempo(self) -> float:
        #среднее за последние 4 нед.
        last = self.weekly[-4:]
        return sum(last) / len(last) if last else 0.0

    @property
    def trend(self) -> float | None:
        #последние 4 нед. к предыдущим 4 (0.2 = +20%)
        prev = self.weekly[-8:-4]
        if len(prev) < 4 or sum(prev) == 0:
            return None
        return self.tempo / (sum(prev) / len(prev)) - 1

    @property
    def solo_files(self) -> list[HotSpot]:
        #часто меняются, но знает 1 человек
        return [h for h in self.hot if len(h.authors) == 1 and h.changes >= 3
                and not h.file.lower().endswith((".md", ".txt", ".rst"))]


def find_todos(commits: list[Commit]) -> list[tuple[str, str]]:
    #TODO/FIXME только из добавленных строк diff
    found, seen = [], set()
    for c in commits:
        for f in c.files:
            for line in (f.patch or "").splitlines():
                if not line.startswith("+") or line.startswith("+++"):
                    continue
                m = TODO_RE.search(line)
                if m and m.group(2).strip() and (f.filename, m.group(2).strip()) not in seen:
                    seen.add((f.filename, m.group(2).strip()))
                    found.append((f.filename, f"{m.group(1).upper()}: {m.group(2).strip()[:80]}"))
    return found


def hot_spots(commits: list[Commit], top: int = 5) -> list[HotSpot]:
    changes: Counter = Counter()
    authors: dict[str, set] = {}
    for c in commits:
        for f in c.files:
            if SKIP_FILES.search(f.filename):
                continue
            changes[f.filename] += 1
            authors.setdefault(f.filename, set()).add(c.author)
    return [HotSpot(name, n, sorted(authors[name])) for name, n in changes.most_common(top)]


def bus_factor(commits: list[Commit]) -> tuple[int, list[str]]:
    #сколько людей делают больше 50% коммитов
    counts = Counter(c.author for c in commits).most_common()
    total, acc, people = len(commits), 0, []
    for author, n in counts:
        people.append(author)
        acc += n
        if acc * 2 > total:
            break
    return len(people), people


async def collect_future(gh: GitHubClient, repo: str) -> FutureData:
    until = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    since = until - timedelta(weeks=FUTURE_WEEKS)
    info = await gh.get_repo(repo)
    default = info.get("default_branch") or "main"
    main_commits = await gh.get_commits(repo, since, until, max_pages=5)
    #+ коммиты активных веток, которых нет в основной
    unmerged = await collect_unmerged(gh, repo, default, {c.sha for c in main_commits}, since, until)
    commits = sorted(main_commits + unmerged, key=lambda c: c.date, reverse=True)

    #не больше 8 запросов разом
    sem = asyncio.Semaphore(8)

    async def detail(c: Commit) -> Commit:
        async with sem:
            return await gh.get_commit_detail(repo, c.sha)
    picked = [c for c in commits if not c.title.lower().startswith("merge")][:DETAIL_COMMITS]
    details = [d for d in await asyncio.gather(*(detail(c) for c in picked), return_exceptions=True)
               if isinstance(d, Commit)]

    issues_open = await gh.get_issues(repo, state="open")
    issues_recent = await gh.get_issues(repo, since)
    closed = sum(1 for i in issues_recent if i.closed_at and i.closed_at >= since)
    pulls = await gh.get_pulls(repo)
    merge_hours = [(p.merged_at - p.created_at).total_seconds() / 3600 for p in pulls
                   if p.merged_at and p.merged_at >= since]
    by_branch = Counter(c.branch for c in unmerged)

    bf, top = bus_factor(commits)
    #пустые недели в начале отрезаем, иначе врут про тренд
    weekly = weekly_counts([c.date.date() for c in commits], since.date(), until.date())
    lead = next((i for i, n in enumerate(weekly) if n), len(weekly))
    return FutureData(
        repo=repo, description=info.get("description") or "", default_branch=default,
        since=since + timedelta(weeks=lead),
        weekly=weekly[lead:],
        commits=commits, hot=hot_spots(details), bus_factor=bf, top_authors=top, todos=find_todos(details),
        open_issues=sorted(issues_open, key=lambda i: i.created_at)[:20],
        open_prs=[p for p in pulls if p.state == "open"], unmerged=dict(by_branch),
        median_merge_hours=median(merge_hours) if merge_hours else None,
        issues_closed_per_week=closed / FUTURE_WEEKS,
    )


def parse_plan(text: str) -> dict | None:
    #LLM может обернуть JSON в текст
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data.get("steps"), list) else None


def data_plan(fd: FutureData) -> list[dict]:
    #план без LLM — по PR, веткам и issues
    steps = []
    now = datetime.now(timezone.utc)
    for p in sorted(fd.open_prs, key=lambda p: p.created_at)[:2]:
        days_open = (now - p.created_at).days
        usual = f", обычно мержат за {max(1, round(fd.median_merge_hours / 24))} дн." if fd.median_merge_hours else ""
        steps.append({"step": f"Довести PR «{p.title}»", "why": f"висит {days_open} дн.{usual}", "eta": None})
    with_pr = {p.head for p in fd.open_prs}  #ветки с PR не дублируем
    for branch, n in [(b, n) for b, n in fd.unmerged.items() if b not in with_pr][:2]:
        steps.append({"step": f"Влить ветку {branch}", "why": f"коммитов не в основной: {n}, PR нет", "eta": None})
    rate = fd.issues_closed_per_week
    for k, issue in enumerate(fd.open_issues[:3], start=1):
        eta = f"~{max(1, round(k / rate))} нед." if rate > 0 else None
        steps.append({"step": f"Закрыть «{issue.title}»", "why": "самая старая открытая issue", "eta": eta})
    return steps[:5]


async def build_future_report(gh: GitHubClient, llm: LLM, repo: str, progress: dict | None = None):
    from bot.report import Report  #тут, иначе циклический импорт
    fd = await collect_future(gh, repo)
    charts = [("tempo.png", tempo_chart(fd.weekly, fd.since, repo))]
    if progress is not None:
        progress["text"] = format_future(fd, data_plan(fd), None, used_llm=False)
        progress["charts"] = charts

    plan, now, used_llm = None, None, False
    if llm.enabled:
        ctx = {
            "repo": repo, "description": fd.description,
            "tempo_commits_per_week": round(fd.tempo, 1),
            "commit_titles": [(f"[{c.branch}] " if c.branch else "") + f"{c.author}: {c.title}"
                              for c in fd.commits[:40]],
            "most_changed_files": [f"{h.file} ({h.changes})" for h in fd.hot],
            "todos": [f"{f}: {t}" for f, t in fd.todos[:15]],
            "open_issues": [i.title for i in fd.open_issues],
            "open_prs": [p.title for p in fd.open_prs],
            "unmerged_branches": fd.unmerged,
        }
        try:
            data = parse_plan(await llm.complete(FUTURE_SYSTEM, json.dumps(ctx, ensure_ascii=False), max_tokens=800))
        except LLMError:
            data = None
        if data:
            #сроки сами: копим коммиты и делим на темп
            acc = 0
            plan = []
            for s in data["steps"][:5]:
                commits = s.get("commits") if isinstance(s.get("commits"), (int, float)) else 5
                acc += max(1, commits)
                eta = f"~{max(1, round(acc / fd.tempo))} нед." if fd.tempo > 0 else None
                plan.append({"step": str(s.get("step", "")), "why": str(s.get("why", "")), "eta": eta})
            now = {"now": data.get("now"), "abandoned": data.get("abandoned") or []}
            used_llm = True
    text = format_future(fd, plan or data_plan(fd), now, used_llm)
    return Report(text, charts, used_llm)


def format_future(fd: FutureData, plan: list[dict], llm_extra: dict | None, used_llm: bool) -> str:
    lines = [f"🔭 Предсказание темпа, планов и рисков {fd.repo}", ""]
    if fd.unmerged:
        branches = ", ".join(f"{b} ({n})" for b, n in fd.unmerged.items())
        lines.append(f"🌿 Учтены ветки: {fd.default_branch} + {branches}")
    else:
        lines.append(f"🌿 Активных веток кроме {fd.default_branch} нет, считаю по ней")
    trend = fd.trend
    if trend is None:
        trend_txt = "тренд пока не посчитать (мало истории)"
    else:
        arrow = "↑" if trend > 0.1 else "↓" if trend < -0.1 else "→"
        trend_txt = f"тренд {arrow} {trend:+.0%} (последние 4 нед. к предыдущим 4)"
    lines.append(f"📈 Темп: ~{fd.tempo:.0f} коммитов в неделю, {trend_txt}")

    if fd.hot:
        lines.append("🔥 Чаще всего меняются: " + ", ".join(f"{h.file} ({h.changes})" for h in fd.hot[:3]))
    if fd.commits:
        who = ", ".join(fd.top_authors)
        lines.append(f"🚌 Bus factor: {fd.bus_factor} — больше половины коммитов делает {who}")
    for h in fd.solo_files[:2]:
        lines.append(f"⚠️ {h.file} знает только {h.authors[0]}")
    if fd.todos:
        lines += ["", "📌 TODO в новом коде"] + [f"• {f}: {t}" for f, t in fd.todos[:4]]

    if llm_extra and llm_extra.get("now"):
        lines += ["", f"🛠 Сейчас: {llm_extra['now']}"]
    if plan:
        lines += ["", "🧭 Что, вероятно, дальше"]
        for k, s in enumerate(plan, start=1):
            eta = f" — {s['eta']}" if s.get("eta") else ""
            lines.append(f"{k}. {s['step']}{eta}")
            if s.get("why"):
                lines.append(f"   {s['why']}")
    if llm_extra and llm_extra.get("abandoned"):
        lines += ["", "💤 Похоже заброшено"] + [f"• {a}" for a in llm_extra["abandoned"][:3]]

    lines.append("")
    lines.append("ℹ️ План — гипотеза LLM по истории проекта, сроки — по темпу команды" if used_llm
                 else "ℹ️ План собран по открытым PR, веткам и issues (LLM не подключена)")
    return "\n".join(lines)
