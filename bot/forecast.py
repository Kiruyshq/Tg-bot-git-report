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


@dataclass
class BacklogForecast:
    #прогноз бэклога: issues и закрывают, и открывают, поэтому он может расти
    remaining: int
    opened: list[int]
    throughput: list[int]
    start: date
    weeks: np.ndarray            #недель до нуля в каждой симуляции (inf — не дошли)
    paths: np.ndarray            #открыто по неделям: симуляции × недели

    @property
    def net_per_week(self) -> float:
        #минус — тает
        return float(np.mean(np.asarray(self.opened) - np.asarray(self.throughput)))

    @property
    def close_chance(self) -> float:
        #шанс закрыть всё за год
        return float(np.mean(np.isfinite(self.weeks)))

    def percentile_weeks(self, q: float) -> float:
        #без интерполяции, иначе между inf выходит nan
        return float(np.percentile(self.weeks, q, method="inverted_cdf"))

    def percentile_date(self, q: float) -> date | None:
        w = self.percentile_weeks(q)
        return None if np.isinf(w) else self.start + timedelta(weeks=w)

    def open_after(self, weeks: int, q: float) -> int:
        return int(round(np.percentile(self.paths[:, min(weeks, self.paths.shape[1] - 1)], q)))


def simulate_backlog(remaining: int, opened: list[int], closed: list[int], start: date,
                     n_sims: int = 10_000, horizon_weeks: int = 52, seed: int | None = 42) -> BacklogForecast | None:
    #каждая будущая неделя = случайная прошлая целиком (открыли и закрыли)
    opened_a, closed_a = np.asarray(opened, dtype=float), np.asarray(closed, dtype=float)
    if len(closed_a) == 0 or (opened_a.sum() == 0 and closed_a.sum() == 0):
        return None
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(closed_a), size=(n_sims, horizon_weeks))
    paths = np.empty((n_sims, horizon_weeks + 1))
    paths[:, 0] = remaining
    for w in range(horizon_weeks):  #по неделям, тк ниже нуля бэклог не уходит
        paths[:, w + 1] = np.maximum(paths[:, w] + opened_a[idx[:, w]] - closed_a[idx[:, w]], 0)
    zero = paths[:, 1:] == 0
    weeks = np.where(zero.any(axis=1), zero.argmax(axis=1) + 1, np.inf) if remaining > 0 else np.zeros(n_sims)
    return BacklogForecast(remaining, list(opened), list(closed), start, weeks, paths)
