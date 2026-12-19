#графики: matplotlib рисует PNG, бот отправляет картинку в чат
import io
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timedelta

import matplotlib

matplotlib.use("Agg")  #рисуем без окна, у бота нет экрана
import matplotlib.dates as mdates  
import matplotlib.pyplot as plt  
from matplotlib.ticker import MaxNLocator  

from bot.forecast import Forecast  
from bot.models import Commit  

PALETTE = ["#2a9d8f", "#e76f51", "#457b9d", "#e9c46a", "#8d6cab", "#a8a8a8"]


def _to_png(fig) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, bbox_inches="tight")
    plt.close(fig)
    return buf.getvalue()


def _style(ax, title: str, ylabel: str) -> None:
    ax.set_title(title)
    ax.set_ylabel(ylabel)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m"))
    ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    ax.spines[["top", "right"]].set_visible(False)
    ax.grid(axis="y", alpha=0.3)


def activity_chart(commits: list[Commit], since: datetime, until: datetime, repo: str,
                   key: Callable[[Commit], str] | None = None) -> bytes:
    #коммиты по дням, столбики по авторам (топ-5)
    #key меняет группировку, например по репозиториям для сводного отчёта
    key = key or (lambda c: c.author)
    days = [since.date() + timedelta(days=i) for i in range((until.date() - since.date()).days + 1)]
    top = [a for a, _ in Counter(key(c) for c in commits).most_common(5)]
    per_author = {a: Counter() for a in top + ["другие"]}
    for c in commits:
        per_author[key(c) if key(c) in top else "другие"][c.date.date()] += 1

    fig, ax = plt.subplots(figsize=(9, 4))
    bottom = [0] * len(days)
    for color, (author, counts) in zip(PALETTE, per_author.items()):
        values = [counts[d] for d in days]  
        if sum(values) == 0:
            continue
        ax.bar(days, values, bottom=bottom, color=color, label=author, width=0.8)
        bottom = [b + v for b, v in zip(bottom, values)]
    _style(ax, f"Коммиты по дням — {repo}", "коммитов")
    if commits:
        ax.legend(frameon=False, fontsize=8, loc="best")
    fig.autofmt_xdate()
    return _to_png(fig)


def burndown_chart(history: list[tuple[date, int]], forecast: Forecast, repo: str) -> bytes:
    #сколько проблем было открыто, те как было по факту и прогноз с разбросом
    fig, ax = plt.subplots(figsize=(9, 4))
    if history:
        xs, ys = zip(*history)
        ax.step(xs, ys, where="post", color="#264653", lw=2, label="факт: открыто issues")

    today, rem = forecast.start, forecast.remaining
    p10, p50, p90 = (forecast.percentile_date(q) for q in (10, 50, 90))
    if p50:
        ax.plot([today, p50], [rem, 0], "--", color="#e76f51", lw=2, label=f"прогноз, медиана: {p50:%d.%m.%Y}")
    if p10 and p90:
        ax.fill([today, p10, p90], [rem, 0, 0], color="#e76f51", alpha=0.15,
                label=f"80% интервал: {p10:%d.%m} – {p90:%d.%m.%Y}")
    _style(ax, f"Burndown issues — {repo}", "открыто issues")
    ax.set_ylim(bottom=0)
    ax.grid(alpha=0.3)
    ax.legend(frameon=False, fontsize=8)
    fig.autofmt_xdate()
    return _to_png(fig)
