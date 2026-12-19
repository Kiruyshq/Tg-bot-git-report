#инлайн-кнопки под сообщениями
#в callback_data влезает только 64 байта, поэтому вместо owner/repo кладём короткий id (rid)
import hashlib

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

ALL = "all"  #«все репозитории» для сводного отчёта


def rid(repo: str) -> str:
    #короткий id репо: одинаковый всегда, поэтому кнопки работают и после перезапуска бота
    return hashlib.sha1(repo.encode()).hexdigest()[:10]


def _kb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data) for text, data in row] for row in rows
    ])


def after_report(repo: str, days: int, several: bool) -> InlineKeyboardMarkup:
    #кнопки под отчётом: другой период, прогноз, changelog, сводка по всем
    other = 30 if days == 14 else 14
    key = ALL if repo == ALL else rid(repo)
    rows = [[(f"📅 За {other} дней", f"r:{key}:{other}")]]
    if repo != ALL:
        rows[0].append(("🔮 Прогноз", f"f:{key}:0"))
        rows.append([("📝 Changelog", f"c:{key}:30")])
        if several:
            rows[1].append(("📚 Все репо сразу", f"r:{ALL}:{days}"))
    return _kb(rows)


def pick_repo(repos: list[str], cmd: str, days: int) -> InlineKeyboardMarkup:
    #выбор репо кнопками, когда их в чате несколько
    rows = [[(r if len(r) <= 40 else r[:37] + "…", f"{cmd}:{rid(r)}:{days}")] for r in repos]
    if cmd == "r":
        rows.append([("📚 Все сразу", f"r:{ALL}:{days}")])
    return _kb(rows)


def slow() -> InlineKeyboardMarkup:
    #кнопки, если отчёт собирается слишком долго
    return _kb([[("📄 Шаблонный отчёт", "s:tpl"), ("⏳ Подождать", "s:wait")],
                [("✖ Отменить", "s:cancel")]])
