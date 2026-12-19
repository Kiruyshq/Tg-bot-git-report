#прогноз по issues: сколько задач открыто, как быстро их закрывают и как быстро появляются новые
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from bot.forecast import BacklogForecast, simulate_backlog, weekly_counts
from bot.github_client import GitHubClient

HISTORY_WEEKS = 12  #по скольким прошлым неделям считаем скорость


@dataclass
class ForecastResult:
    open_issues: int
    forecast: BacklogForecast | None
    history: list[tuple[date, int]]  #для burndown: дата и сколько issues было открыто
    weeks_of_history: int


async def build_forecast(gh: GitHubClient, repo: str) -> ForecastResult:
    today = datetime.now(timezone.utc).date()

    #не берём недели до создания репозитория, там только нули
    created = datetime.fromisoformat((await gh.get_repo(repo))["created_at"].replace("Z", "+00:00")).date()
    start = max(today - timedelta(weeks=HISTORY_WEEKS), created)
    since = datetime.combine(start, datetime.min.time(), timezone.utc)

    open_now = len(await gh.get_issues(repo, state="open"))
    recent = await gh.get_issues(repo, since)  #всё что открыли или закрыли за период

    #сколько issues закрывали и открывали по неделям
    closed_dates = [i.closed_at.date() for i in recent if i.closed_at]
    throughput = weekly_counts(closed_dates, start, today)
    opened = weekly_counts([i.created_at.date() for i in recent], start, today)

    #история для графика: сколько было открыто в конце каждой недели
    #считаем назад от сегодня: открытые сейчас, минус созданные позже, плюс закрытые позже
    history = []
    for k in range(len(throughput), -1, -1):
        point = today - timedelta(weeks=k)
        created_after = sum(1 for i in recent if i.created_at.date() > point)
        closed_after = sum(1 for d in closed_dates if d > point)
        history.append((point, max(0, open_now - created_after + closed_after)))

    forecast = simulate_backlog(open_now, opened, throughput, today)
    return ForecastResult(open_now, forecast, history, len(throughput))
