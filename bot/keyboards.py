#инлайн-кнопки под сообщениями
#в callback_data только 64 байта, поэтому короткий id вместо owner/repo
import hashlib
from datetime import datetime

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

ALL = "all"  #все репо (сводка)


def rid(repo: str) -> str:
    #одинаковый всегда — кнопки живут и после перезапуска
    return hashlib.sha1(repo.encode()).hexdigest()[:10]


def _kb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data) for text, data in row] for row in rows
    ])


def after_report(repo: str, days: int, several: bool) -> InlineKeyboardMarkup:
    other = 30 if days == 14 else 14
    key = ALL if repo == ALL else rid(repo)
    rows = [[(f"📅 За {other} дней", f"r:{key}:{other}")]]
    if repo != ALL:
        rows[0].append(("🔮 Прогноз", f"f:{key}:0"))
        rows.append([("📝 Changelog", f"c:{key}:30"), ("🌿 Ветки", f"bl:{key}:30")])
        if several:
            rows.append([("📚 Все репо сразу", f"r:{ALL}:{days}")])
    return _kb(rows)


def branches(repo: str, names: list[str], default: str, days: int) -> InlineKeyboardMarkup:
    #основная 1й со звёздочкой, максимум 30
    names = sorted(names, key=lambda b: (b != default, b))[:30]
    return _kb([[(("⭐ " if b == default else "🌿 ") + (b if len(b) <= 40 else b[:37] + "…"),
                  f"b:{rid(repo)}:{rid(b)}:{days}")] for b in names])


def age(when: datetime, now: datetime) -> str:
    days = (now - when).days
    return "сегодня" if days <= 0 else "вчера" if days == 1 else f"{days} дн."


def recent_branches(repo: str, heads: list[tuple[str, datetime]], total: int, days: int,
                    now: datetime) -> InlineKeyboardMarkup:
    rows = [[(f"🌿 {b if len(b) <= 30 else b[:27] + '…'} · {age(d, now)}", f"b:{rid(repo)}:{rid(b)}:{days}")]
            for b, d in heads]
    rows.append([(f"📋 Все ветки ({total})", f"ba:{rid(repo)}:{days}")])
    return _kb(rows)


def after_branch(repo: str, days: int) -> InlineKeyboardMarkup:
    other = 30 if days != 30 else 7
    key = rid(repo)
    return _kb([[("🌿 Другие ветки", f"bl:{key}:{days}"), ("📊 Отчёт по репо", f"r:{key}:7")],
                [(f"📅 Ветки за {other} дней", f"bl:{key}:{other}")]])


def pick_repo_for_branch(repos: list[str], branch: str, days: int) -> InlineKeyboardMarkup:
    #ветку назвали, а репо несколько
    return _kb([[(r if len(r) <= 40 else r[:37] + "…", f"b:{rid(r)}:{rid(branch)}:{days}")] for r in repos])


def pick_repo(repos: list[str], cmd: str, days: int) -> InlineKeyboardMarkup:
    rows = [[(r if len(r) <= 40 else r[:37] + "…", f"{cmd}:{rid(r)}:{days}")] for r in repos]
    if cmd == "r":
        rows.append([("📚 Все сразу", f"r:{ALL}:{days}")])
    return _kb(rows)


def slow() -> InlineKeyboardMarkup:
    return _kb([[("📄 Шаблонный отчёт", "s:tpl"), ("⏳ Подождать", "s:wait")],
                [("✖ Отменить", "s:cancel")]])


def after_forecast(repo: str) -> InlineKeyboardMarkup:
    return _kb([[("🔭 Предсказание темпа, планов и рисков", f"fu:{rid(repo)}:0")]])


def after_future(repo: str) -> InlineKeyboardMarkup:
    key = rid(repo)
    return _kb([[("🔮 Прогноз по issues", f"f:{key}:0"), ("📊 Отчёт", f"r:{key}:7")]])
