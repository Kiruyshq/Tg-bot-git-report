#прогноз сроков методом Монте-Карло

from dataclasses import dataclass
from datetime import date, timedelta

import numpy as np


@dataclass
class Forecast:
    remaining: int
    weeks: np.ndarray        #сколько недель ушло в каждой симуляции
    throughput: list[int]    
    start: date

    def percentile_weeks(self, q: float) -> float:
        return float(np.percentile(self.weeks, q))

    def percentile_date(self, q: float) -> date | None:
        w = self.percentile_weeks(q)
        return None if np.isinf(w) else self.start + timedelta(weeks=w)


def monte_carlo(remaining: int, throughput: list[int], start: date,
                n_sims: int = 10_000, horizon_weeks: int = 104, seed: int | None = 42) -> Forecast | None:
    #вернёт None если прогноз не строится (нет истории или ничего не закрывали)
    samples = np.asarray(throughput, dtype=float)
    if remaining <= 0:
        return Forecast(0, np.zeros(n_sims), list(throughput), start)
    if len(samples) == 0 or samples.sum() == 0:
        return None

    rng = np.random.default_rng(seed)
    #матрица симуляций на недели
    future = rng.choice(samples, size=(n_sims, horizon_weeks), replace=True)
    done = future.cumsum(axis=1)
    finished = done >= remaining
    weeks = np.where(finished.any(axis=1), finished.argmax(axis=1) + 1, np.inf)
    return Forecast(remaining, weeks, list(throughput), start)


def weekly_counts(dates: list[date], start: date, end: date) -> list[int]:
    #раскладываем события по неделям (если пустые, то 0, иначе не корректно)
    n_weeks = max(1, (end - start).days // 7)
    weekly = [0] * n_weeks
    for d in dates:
        idx = (end - d).days // 7
        if 0 <= idx < n_weeks:
            weekly[n_weeks - 1 - idx] += 1
    return weekly
