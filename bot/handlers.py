#обработчики команд Telegram
import re
from html import escape

from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import BufferedInputFile, Message

from bot.analytics import build_forecast
from bot.charts import burndown_chart
from bot.db import Storage
from bot.formatting import format_forecast
from bot.github_client import GitHubClient, GitHubError, collect_activity
from bot.llm import LLM
from bot.report import build_full_report, make_changelog, split_message
from bot.scheduler import DAY_NAMES, DAYS, ReportScheduler

#понимаем owner/repo, и ссылку https://github.com/owner/repo
REPO_RE = re.compile(r"^(?:https?://github\.com/)?([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")
DEFAULT_DAYS = 7

HELP = (
    "<b>Tg-bot git report</b> — следит за прогрессом GitHub-проектов.\n\n"
    "<b>Репозитории</b>\n"
    "/add_repo owner/repo — начать отслеживать\n"
    "/repos — список отслеживаемых\n"
    "/remove_repo owner/repo — перестать отслеживать\n\n"
    "<b>Отчёты</b>\n"
    "/report [repo] [дней] — отчёт за период (по умолчанию 7 дней), LLM читает код\n"
    "/forecast [repo] — когда закроем открытые issues, burndown\n"
    "/changelog [repo] [дней] — CHANGELOG.md (по умолчанию 30 дней)\n\n"
    "<b>Заметки</b> — работа, которой нет в git\n"
    "/note текст — записать\n"
    "/notes — последние заметки\n\n"
    "<b>Автоотчёт</b>\n"
    "/subscribe [день] [час] — отчёт каждую неделю (по умолчанию вс 20)\n"
    "/unsubscribe — отключить\n\n"
    "Если репозиторий в чате один, его можно не указывать."
)


def parse_repo(text: str | None) -> str | None:
    #достаём owner/repo из строки, None иначе
    if not text:
        return None
    m = REPO_RE.match(text.strip())
    return f"{m.group(1)}/{m.group(2)}" if m else None


def parse_args(args: str | None) -> tuple[str | None, int | None]:
    repo, days = None, None
    for token in (args or "").split():
        if token.isdigit():
            days = int(token)
        else:
            repo = parse_repo(token) or repo
    return repo, days


class UserError(Exception):
    pass


def resolve_repo(storage: Storage, chat_id: int, repo: str | None) -> str:
    #какой репозиторий имеется в виду: указанный явно или единственный в чате
    if repo:
        return repo
    repos = storage.list_repos(chat_id)
    if not repos:
        raise UserError("Сначала добавь репозиторий: <code>/add_repo owner/repo</code>")
    if len(repos) > 1:
        names = "\n".join(f"• <code>{escape(r)}</code>" for r in repos)
        raise UserError(f"В чате несколько репозиториев, укажи какой:\n{names}")
    return repos[0]


def setup(storage: Storage, github: GitHubClient, llm: LLM, scheduler: ReportScheduler) -> Router:
    #собираем роутер с командами
    #storage, github и llm приходят параметрами
    router = Router()

    async def pick_repo(message: Message, command: CommandObject) -> tuple[str | None, int | None]:
        #общий разбор аргументов, None иначе
        repo_arg, days = parse_args(command.args)
        try:
            return resolve_repo(storage, message.chat.id, repo_arg), days
        except UserError as e:
            await message.answer(str(e))
            return None, None

    #репозитории
    @router.message(Command("start", "help"))
    async def cmd_help(message: Message):
        await message.answer(HELP)

    @router.message(Command("add_repo"))
    async def cmd_add_repo(message: Message, command: CommandObject):
        repo = parse_repo(command.args)
        if not repo:
            await message.answer("Формат: <code>/add_repo owner/repo</code>")
            return
        try:
            info = await github.get_repo(repo)
        except GitHubError as e:
            await message.answer(f"❌ {escape(str(e))}")
            return
        repo = info["full_name"]
        added = storage.add_repo(message.chat.id, repo)
        text = "Добавил" if added else "Уже отслеживаю"
        desc = f"\n<i>{escape(info['description'])}</i>" if info.get("description") else ""
        await message.answer(f"{text} <b>{escape(repo)}</b>{desc}")

    @router.message(Command("repos"))
    async def cmd_repos(message: Message):
        repos = storage.list_repos(message.chat.id)
        if not repos:
            await message.answer("Пока пусто. Добавь: <code>/add_repo owner/repo</code>")
            return
        await message.answer("Отслеживаю:\n" + "\n".join(f"• {escape(r)}" for r in repos))

    @router.message(Command("remove_repo"))
    async def cmd_remove_repo(message: Message, command: CommandObject):
        repo = parse_repo(command.args)
        if repo and storage.remove_repo(message.chat.id, repo):
            await message.answer(f"Больше не слежу за <b>{escape(repo)}</b>")
        else:
            await message.answer("Такого репозитория нет в списке. Посмотри /repos")

    #отчёты
    @router.message(Command("report"))
    async def cmd_report(message: Message, command: CommandObject):
        repo, days = await pick_repo(message, command)
        if not repo:
            return
        wait = await message.answer("⏳ Собираю данные и читаю код… Это займёт до минуты.")
        try:
            report = await build_full_report(github, llm, storage, repo, days or DEFAULT_DAYS, message.chat.id)
        except GitHubError as e:
            await wait.edit_text(f"❌ {escape(str(e))}")
            return
        await wait.delete()
        #текст от LLM шлём без HTML, чтобы случайный < не сломал сообщение
        for chunk in split_message(report.text):
            await message.answer(chunk, parse_mode=None)
        for name, png in report.charts:
            await message.answer_photo(BufferedInputFile(png, name))

    @router.message(Command("forecast"))
    async def cmd_forecast(message: Message, command: CommandObject):
        repo, _ = await pick_repo(message, command)
        if not repo:
            return
        wait = await message.answer("⏳ Считаю скорость команды и симулирую будущее…")
        try:
            fr = await build_forecast(github, repo)
        except GitHubError as e:
            await wait.edit_text(f"❌ {escape(str(e))}")
            return
        await wait.edit_text(format_forecast(fr, repo))
        if fr.forecast and fr.forecast.remaining > 0:
            png = burndown_chart(fr.history, fr.forecast, repo)
            await message.answer_photo(BufferedInputFile(png, "burndown.png"))

    @router.message(Command("changelog"))
    async def cmd_changelog(message: Message, command: CommandObject):
        repo, days = await pick_repo(message, command)
        if not repo:
            return
        days = days or 30
        wait = await message.answer("⏳ Составляю changelog…")
        try:
            act = await collect_activity(github, repo, days)
        except GitHubError as e:
            await wait.edit_text(f"❌ {escape(str(e))}")
            return
        title = f"Changelog {repo}: {act.since:%d.%m.%Y} – {act.until:%d.%m.%Y}"
        md = await make_changelog(llm, act.commits, title)
        await wait.delete()
        await message.answer_document(BufferedInputFile(md.encode("utf-8"), "CHANGELOG.md"),
                                      caption=f"Коммитов за {days} дн.: {len(act.commits)}")

    #заметки
    @router.message(Command("note"))
    async def cmd_note(message: Message, command: CommandObject):
        if not command.args:
            await message.answer("Формат: <code>/note читал статью про map matching</code>")
            return
        author = message.from_user.full_name if message.from_user else "?"
        storage.add_note(message.chat.id, author, command.args.strip())
        await message.answer("📝 Записал. Заметка попадёт в отчёт.")

    @router.message(Command("notes"))
    async def cmd_notes(message: Message):
        notes = storage.get_notes(message.chat.id, limit=10)
        if not notes:
            await message.answer("Заметок пока нет. Добавь: <code>/note текст</code>")
            return
        lines = [f"• <i>{n['created_at'][:10]}</i> {escape(n['author'])}: {escape(n['text'])}" for n in notes]
        await message.answer("📝 <b>Последние заметки</b>\n" + "\n".join(lines))

    #автоотчёт
    @router.message(Command("subscribe"))
    async def cmd_subscribe(message: Message, command: CommandObject):
        day, hour = "sun", 20
        for token in (command.args or "").lower().split():
            if token in DAYS:
                day = DAYS[token]
            elif token.isdigit() and 0 <= int(token) <= 23:
                hour = int(token)
            else:
                await message.answer("Формат: <code>/subscribe вс 20</code> (дни: пн вт ср чт пт сб вс)")
                return
        if not storage.list_repos(message.chat.id):
            await message.answer("Сначала добавь репозиторий: <code>/add_repo owner/repo</code>")
            return
        scheduler.subscribe(message.chat.id, day, hour)
        await message.answer(f"🔔 Буду присылать отчёт каждую неделю: {DAY_NAMES[day]} в {hour}:00")

    @router.message(Command("unsubscribe"))
    async def cmd_unsubscribe(message: Message):
        removed = scheduler.unsubscribe(message.chat.id)
        await message.answer("🔕 Автоотчёт отключён" if removed else "Автоотчёт и так не был включён")

    return router
