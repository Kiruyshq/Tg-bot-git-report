#тесты: python -m pytest -v
#интернет не нужен, гит и тг подменены фейками
import asyncio
from datetime import date, datetime, timedelta, timezone

from aiogram import Dispatcher
from fake_telegram import cb_update, make_bot, msg_update

from bot.analytics import build_forecast
from bot.db import Storage
from bot.demo import DEMO_REPO, build_data, make_transport
from bot.forecast import monte_carlo, weekly_counts
from bot.github_client import GitHubClient, collect_activity
from bot.handlers import parse_args, parse_repo, setup
from bot.keyboards import ALL, rid
from bot.llm import LLM
from bot.metrics import pr_stats, silent_authors
from bot.models import Commit, FileChange
from bot.report import build_diff_text, build_full_report, build_summary_report, split_message
from bot.scheduler import ReportScheduler

NO_LLM = LLM(None, None, "")


def gh(counter: list | None = None) -> GitHubClient:
    return GitHubClient(transport=make_transport(counter=counter))


def run(coro):
    return asyncio.run(coro)


#разбор команд

def test_parse_repo_понимает_разные_ссылки():
    assert parse_repo("owner/repo") == "owner/repo"
    assert parse_repo("https://github.com/petergpt/cpp-3d-styles/releases/tag/v1.0.0") == "petergpt/cpp-3d-styles"
    assert parse_repo("https://www.github.com/a/b.git") == "a/b"
    assert parse_repo("https://github.com/a/b/tree/main/src") == "a/b"
    assert parse_repo("https://github.com/a/b?tab=readme") == "a/b"
    assert parse_repo("просто текст") is None


def test_parse_args_любой_порядок_и_all():
    assert parse_args("14 owner/repo") == ("owner/repo", 14)
    assert parse_args("all 30") == (ALL, 30)
    assert parse_args("все") == (ALL, None)
    assert parse_args(None) == (None, None)


#прогноз

def test_monte_carlo_при_постоянной_скорости_ответ_точный():
    #всегда 2 задачи в неделю → 10 задач ровно за 5 недель, без разброса
    f = monte_carlo(10, [2, 2, 2, 2], date(2027, 1, 1))
    assert f.percentile_weeks(50) == f.percentile_weeks(95) == 5
    assert f.percentile_date(50) == date(2027, 2, 5)


def test_monte_carlo_разброс_и_невозможный_прогноз():
    f = monte_carlo(6, [0, 1, 2, 3], date(2027, 1, 1))
    assert f.percentile_weeks(50) <= f.percentile_weeks(80) <= f.percentile_weeks(95)
    assert monte_carlo(5, [0, 0, 0], date(2027, 1, 1)) is None   #ничего не закрывали
    assert monte_carlo(0, [1], date(2027, 1, 1)).remaining == 0  #всё уже закрыто


def test_weekly_counts_оставляет_пустые_недели():
    end = date(2027, 1, 29)
    assert weekly_counts([date(2027, 1, 28), date(2027, 1, 10)], date(2027, 1, 1), end) == [0, 1, 0, 1]


def test_forecast_на_демо_данных():
    fr = run(build_forecast(gh(), DEMO_REPO))
    assert fr.open_issues > 0 and fr.forecast is not None
    assert fr.forecast.percentile_date(50) > datetime.now(timezone.utc).date()


#отчёт

def test_diff_без_мусорных_файлов():
    c = Commit("a" * 40, "me", datetime.now(timezone.utc), "upd", "", files=[
        FileChange("poetry.lock", "modified", 500, 400, "junk"),
        FileChange("bot/game.py", "modified", 3, 1, "+def play(): ..."),
    ])
    text = build_diff_text(c)
    assert "bot/game.py" in text and "poetry.lock" not in text


def test_split_message_не_больше_лимита_тг():
    chunks = split_message("x" * 3000 + "\n" + "y" * 3000 + "\n")
    assert len(chunks) == 2 and all(len(c) <= 4000 for c in chunks)


def test_шаблонный_отчёт_со_всеми_разделами():
    storage = Storage(":memory:")
    storage.add_note(1, "Айдар", "читал про OSMnx")
    progress = {}
    report = run(build_full_report(gh(), NO_LLM, storage, DEMO_REPO, 7, 1, progress))
    for part in ["🌿 Ещё не в основной ветке", "🔀 Pull requests", "⚠️ Риски", "Пропал: partner",
                 "Завис PR: Звуковые эффекты", "читал про OSMnx", "LLM не подключена"]:
        assert part in report.text, part
    assert [name for name, _ in report.charts] == ["activity.png", "burndown.png"]
    assert report.charts[0][1][:4] == b"\x89PNG"
    assert "слишком долго" in progress["text"]  #шаблон для кнопки готов заранее


def test_сводный_отчёт_и_сломанный_репо():
    report = run(build_summary_report(gh(), NO_LLM, Storage(":memory:"),
                                      [DEMO_REPO, "demo/second", "nobody/x"], 7, 1))
    assert "по 2 репозиториям" in report.text
    assert "nobody/x" in report.text  #сломанный репо не ломает весь отчёт


#ветки, PR, пульс, кэш

def test_ветки_находят_несмерженные_коммиты_без_повторов():
    act = run(collect_activity(gh(), DEMO_REPO, 7))
    assert act.unmerged_by_branch == {"feature/sound": 2}
    assert not {c.sha for c in act.unmerged} & {c.sha for c in act.recent_commits}


def test_метрики_pr():
    act = run(collect_activity(gh(), DEMO_REPO, 7))
    stats = pr_stats(act)
    assert stats.merged == 2
    assert 10 <= stats.median_merge_hours <= 20
    assert stats.stuck and stats.stuck[0][0] == "Звуковые эффекты"


def test_пульс_находит_пропавшего():
    now = datetime(2027, 1, 30, tzinfo=timezone.utc)
    commits = [Commit(str(i), "partner", now - timedelta(days=10 + i), "x", "") for i in range(5)]
    commits += [Commit("a", "aidar", now - timedelta(days=1), "x", "")]
    commits += [Commit("b", "guest", now - timedelta(days=20), "x", "")]  #1 коммит — не считаем
    assert [s.author for s in silent_authors(commits, now)] == ["partner"]


def test_кэш_не_ходит_в_гит_второй_раз():
    calls = []
    client = gh(calls)
    run(collect_activity(client, DEMO_REPO, 7))
    first = len(calls)

    async def twice():
        await collect_activity(client, DEMO_REPO, 7)
        await collect_activity(client, DEMO_REPO, 7)
    run(twice())
    assert len(calls) == first  #все ответы взяты из кэша


#кнопки и долгий отчёт (фейковый тг)

class SlowLLM(LLM):
    def __init__(self):
        self.enabled, self.model = True, "slow"

    async def complete(self, *args, **kwargs):
        await asyncio.sleep(3)
        return "ответ LLM"


def make_dp(llm: LLM):
    bot, session = make_bot()
    client, storage = gh(), Storage(":memory:")
    dp = Dispatcher()
    dp.include_router(setup(storage, client, llm, ReportScheduler(bot, storage, client, llm, "Europe/Moscow"),
                            slow_after=0.2))
    return dp, bot, session


def buttons(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def test_выбор_репо_кнопками_и_кнопки_под_отчётом():
    async def scenario():
        dp, bot, s = make_dp(NO_LLM)
        await dp.feed_update(bot, msg_update("/add_repo demo/tableverse"))
        await dp.feed_update(bot, msg_update("/add_repo https://github.com/demo/second/tree/main"))
        s.sent.clear()
        await dp.feed_update(bot, msg_update("/report"))
        pick = buttons(s.markups()[-1])
        await dp.feed_update(bot, cb_update(pick[0]))
        return pick, s
    pick, s = run(scenario())
    assert pick == [f"r:{rid(DEMO_REPO)}:7", f"r:{rid('demo/second')}:7", "r:all:7"]
    assert any(t.startswith("📊 Отчёт: demo/tableverse") for t in s.texts())
    assert buttons(s.markups()[-1]) == [f"r:{rid(DEMO_REPO)}:14", f"f:{rid(DEMO_REPO)}:0",
                                        f"c:{rid(DEMO_REPO)}:30", "r:all:7"]


def test_долгий_отчёт_кнопка_шаблон():
    async def scenario():
        dp, bot, s = make_dp(SlowLLM())
        await dp.feed_update(bot, msg_update("/add_repo demo/tableverse"))
        task = asyncio.create_task(dp.feed_update(bot, msg_update("/report")))
        await asyncio.sleep(0.6)
        slow_shown = any("Бот работает долго" in t for t in s.texts())
        await dp.feed_update(bot, cb_update("s:tpl"))
        await asyncio.wait_for(task, 5)
        return slow_shown, s
    slow_shown, s = run(scenario())
    assert slow_shown
    assert any("LLM отвечала слишком долго" in t for t in s.texts())


def test_долгий_отчёт_кнопка_отмена():
    async def scenario():
        dp, bot, s = make_dp(SlowLLM())
        await dp.feed_update(bot, msg_update("/add_repo demo/tableverse"))
        task = asyncio.create_task(dp.feed_update(bot, msg_update("/report")))
        await asyncio.sleep(0.6)
        await dp.feed_update(bot, cb_update("s:cancel"))
        await asyncio.wait_for(task, 5)
        return s
    s = run(scenario())
    assert "✖ Отчёт отменён" in s.texts()
    assert not any(t.startswith("📊") or t == "ответ LLM" for t in s.texts())


def test_демо_данные_одинаковые_при_каждом_запуске():
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert build_data(now) == build_data(now)
