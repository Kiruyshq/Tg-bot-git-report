#графики: matplotlib рисует PNG, бот отправляет картинку в чат
import io
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timedelta

import matplotlib
import numpy as np

matplotlib.use("Agg")  #рисуем без окна, у бота нет экрана
import matplotlib.dates as mdates  
import matplotlib.pyplot as plt  
from matplotlib.ticker import MaxNLocator  

from bot.forecast import BacklogForecast  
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
    #key — по чему группировать (в сводке — по репо)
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


def burndown_chart(history: list[tuple[date, int]], forecast: BacklogForecast, repo: str) -> bytes:
    #открытые issues: факт и веер прогноза (может идти и вверх)
    fig, ax = plt.subplots(figsize=(9, 4))
    if history:
        xs, ys = zip(*history)
        ax.step(xs, ys, where="post", color="#264653", lw=2, label="факт: открыто issues")

    #горизонт: пока почти все симуляции не закроют бэклог, иначе 12 нед.
    p90 = forecast.percentile_weeks(90)
    horizon = int(min(p90 + 2, 52)) if forecast.close_chance >= 0.9 else 12
    days = [forecast.start + timedelta(weeks=w) for w in range(horizon + 1)]
    paths = forecast.paths[:, :horizon + 1]
    low, mid, high = (np.percentile(paths, q, axis=0) for q in (10, 50, 90))
    ax.fill_between(days, low, high, color="#e76f51", alpha=0.15, label="прогноз, 80% интервал")
    ax.plot(days, mid, "--", color="#e76f51", lw=2, label="прогноз, медиана")

    _style(ax, f"Бэклог issues — {repo}", "открыто issues")
    ax.set_ylim(bottom=0)
    ax.grid(alpha=0.3)
    ax.legend(frameon=False, fontsize=8)
    fig.autofmt_xdate()
    return _to_png(fig)


def tempo_chart(weekly: list[int], since: datetime, repo: str) -> bytes:
    #коммиты по неделям и линия тренда
    weeks = [since.date() + timedelta(weeks=i + 1) for i in range(len(weekly))]
    fig, ax = plt.subplots(figsize=(9, 4))
    ax.bar(weeks, weekly, width=5, color=PALETTE[0], label="коммитов за неделю")
    if len(weekly) >= 3 and sum(weekly):
        k, b = np.polyfit(range(len(weekly)), weekly, 1)
        ax.plot(weeks, [k * i + b for i in range(len(weekly))], "--", color=PALETTE[1], lw=2,
                label="тренд " + ("растёт" if k > 0.3 else "падает" if k < -0.3 else "ровный"))
    _style(ax, f"Темп по неделям — {repo}", "коммитов")
    ax.set_ylim(bottom=0)
    ax.legend(frameon=False, fontsize=8, loc="best")
    fig.autofmt_xdate()
    return _to_png(fig)
