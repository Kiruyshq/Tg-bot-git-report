#метрики PR и пульс участников (кто пропал)
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median

from bot.models import Commit, RepoActivity

STUCK_DAYS = 7    #PR висит дольше недели = завис
SILENT_DAYS = 7   #нет коммитов неделю = пропал
MIN_ACTIVE = 3    #но только если до этого было хотя бы 3 коммита (иначе это не участник, а случайный)


@dataclass
class PRStats:
    merged: int
    median_merge_hours: float | None             #сколько в среднем PR ждёт мержа (медиана)
    stuck: list[tuple[str, int]] = field(default_factory=list)  #(название, сколько дней висит)


@dataclass
class Silent:
    author: str
    commits_before: int   #сколько коммитов было за 4 недели
    days_silent: int      #сколько дней уже без коммитов


def pr_stats(act: RepoActivity) -> PRStats:
    merged = act.prs_merged
    hours = [(p.merged_at - p.created_at).total_seconds() / 3600 for p in merged]
    stuck = [(p.title, (act.until - p.created_at).days) for p in act.pulls
             if p.state == "open" and act.until - p.created_at > timedelta(days=STUCK_DAYS)]
    stuck.sort(key=lambda x: -x[1])  #самые старые сверху
    return PRStats(len(merged), median(hours) if hours else None, stuck)


def silent_authors(commits: list[Commit], now: datetime) -> list[Silent]:
    #кто коммитил последние 4 недели, но пропал на последнюю
    total: dict[str, int] = {}
    last: dict[str, datetime] = {}
    for c in commits:
        total[c.author] = total.get(c.author, 0) + 1
        last[c.author] = max(last.get(c.author, c.date), c.date)
    result = [Silent(a, n, (now - last[a]).days) for a, n in total.items()
              if n >= MIN_ACTIVE and now - last[a] > timedelta(days=SILENT_DAYS)]
    return sorted(result, key=lambda s: -s.days_silent)


def format_hours(h: float) -> str:
    #12 ч / 3.5 дн — как читать удобнее
    return f"{h:.0f} ч" if h < 48 else f"{h / 24:.1f} дн"
