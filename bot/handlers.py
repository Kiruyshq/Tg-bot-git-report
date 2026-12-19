#обработчики команд тг
import asyncio
import re
from dataclasses import dataclass
from html import escape

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from bot import keyboards
from bot.analytics import build_forecast
from bot.charts import burndown_chart
from bot.db import Storage
from bot.formatting import format_forecast
from bot.github_client import GitHubClient, GitHubError, collect_activity
from bot.keyboards import ALL, rid
from bot.llm import LLM
from bot.report import Report, build_full_report, build_summary_report, make_changelog, split_message
from bot.scheduler import DAY_NAMES, DAYS, ReportScheduler

#понимаем owner/repo и любую ссылку на гит (даже с хвостом типа /releases/tag/v1.0)
REPO_RE = re.compile(
    r"^(?:(?:https?://)?(?:www\.)?github\.com/)?([\w.-]+)/([\w.-]+?)(?:\.git)?(?:[/?#].*)?$"
)
DEFAULT_DAYS = 7

SLOW_TEXT = ("⏳ Бот работает долго — возможно, что-то не так с репозиторием или он большой.\n\n"
             "Можно сразу получить шаблонный отчёт без LLM или подождать ещё.")

HELP = (
    "<b>Tg-bot git report</b> — следит за прогрессом GitHub-проектов.\n\n"
    "<b>Репозитории</b>\n"
    "/add_repo owner/repo — начать отслеживать (можно просто ссылку)\n"
    "/repos — список отслеживаемых\n"
    "/remove_repo owner/repo — перестать отслеживать\n\n"
    "<b>Отчёты</b>\n"
    "/report [repo] [дней] — отчёт за период (по умолчанию 7 дней), LLM читает код\n"
    "/report_all или /report all — сводный отчёт по всем репозиториям чата\n"
    "/forecast [repo] — когда закроем открытые issues, burndown\n"
    "/changelog [repo] [дней] — CHANGELOG.md (по умолчанию 30 дней)\n\n"
    "<b>Заметки</b> — работа, которой нет в git\n"
    "/note текст — записать\n"
    "/notes — последние заметки\n\n"
    "<b>Автоотчёт</b>\n"
    "/subscribe [день] [час] — отчёт каждую неделю (по умолчанию вс 20)\n"
    "/unsubscribe — отключить\n\n"
    "Если репозиториев несколько, бот предложит выбрать кнопками."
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
        elif token.lower() in ("all", "все"):
            repo = ALL
        else:
            repo = parse_repo(token) or repo
    return repo, days


@dataclass
class Pending:
    #отчёт, который сейчас собирается (нужен для кнопок «шаблонный отчёт» / «отменить»)
    task: asyncio.Task
    progress: dict        #сюда build_full_report кладёт шаблонный текст, как только есть данные
    wait_msg: Message
    target: Message
    kb: object


async def deliver(target: Message, report: Report, kb=None) -> None:
    #текст от LLM шлём без HTML, чтобы случайный < не сломал сообщение
    #кнопки цепляем к самому последнему сообщению (к картинке, если она есть)
    chunks = split_message(report.text)
    for i, chunk in enumerate(chunks):
        last = i == len(chunks) - 1 and not report.charts
        await target.answer(chunk, parse_mode=None, reply_markup=kb if last else None)
    for i, (name, png) in enumerate(report.charts):
        last = i == len(report.charts) - 1
        await target.answer_photo(BufferedInputFile(png, name), reply_markup=kb if last else None)


def setup(storage: Storage, github: GitHubClient, llm: LLM, scheduler: ReportScheduler,
          slow_after: float = 60) -> Router:
    #собираем роутер с командами
    #storage, github и llm приходят параметрами
    router = Router()
    pending: dict[int, Pending] = {}   #chat_id → отчёт, который собирается
    known: dict[str, str] = {}         #rid → owner/repo (для репо, которых нет в списке чата)

    def find_repo(chat_id: int, key: str) -> str | None:
        #по короткому id из кнопки находим owner/repo
        repos = {rid(r): r for r in storage.list_repos(chat_id)}
        return repos.get(key) or known.get(key)

    async def pick_repo(message: Message, command: CommandObject, cmd: str) -> tuple[str | None, int | None]:
        #общий разбор аргументов, None иначе
        #если репо не указан, а их несколько — показываем кнопки выбора
        repo, days = parse_args(command.args)
        if repo:
            known[rid(repo)] = repo
            return repo, days
        repos = storage.list_repos(message.chat.id)
        if not repos:
            await message.answer("Сначала добавь репозиторий: <code>/add_repo owner/repo</code>")
            return None, None
        if len(repos) == 1:
            return repos[0], days
        default = days or (30 if cmd == "c" else DEFAULT_DAYS)
        await message.answer("Какой репозиторий?", reply_markup=keyboards.pick_repo(repos, cmd, default))
        return None, None

    #сами действия: их зовут и команды, и кнопки

    async def run_report(target: Message, chat_id: int, repo: str, days: int) -> None:
        old = pending.get(chat_id)
        if old and not old.task.done():
            await target.answer("⏳ Предыдущий отчёт ещё собирается, подожди или нажми «Отменить»")
            return
        repos = storage.list_repos(chat_id)
        if repo == ALL and not repos:
            await target.answer("Сначала добавь репозиторий: <code>/add_repo owner/repo</code>")
            return

        async def make(progress: dict) -> Report:
            if repo == ALL:
                return await build_summary_report(github, llm, storage, repos, days, chat_id, progress)
            return await build_full_report(github, llm, storage, repo, days, chat_id, progress)

        wait_text = (f"⏳ Собираю сводный отчёт по {len(repos)} репозиториям…" if repo == ALL
                     else "⏳ Собираю данные и читаю код… Это займёт до минуты.")
        kb = keyboards.after_report(repo, days, several=len(repos) > 1)

        wait = await target.answer(wait_text)
        progress: dict = {}
        task = asyncio.create_task(make(progress))
        p = pending[chat_id] = Pending(task, progress, wait, target, kb)

        #ждём slow_after секунд, если не успели — пишем что долго и даём кнопки
        done, _ = await asyncio.wait({task}, timeout=slow_after)
        if not done:
            try:
                await wait.edit_text(SLOW_TEXT, reply_markup=keyboards.slow())
            except Exception:
                pass  #сообщение могли уже удалить
        try:
            report = await task
        except asyncio.CancelledError:
            return  #нажали «шаблонный» или «отменить», дальше разбирается кнопка
        except GitHubError as e:
            await wait.edit_text(f"❌ {escape(str(e))}")
            return
        finally:
            if pending.get(chat_id) is p:
                pending.pop(chat_id)
        await wait.delete()
        await deliver(target, report, kb)

    async def run_forecast(target: Message, repo: str) -> None:
        wait = await target.answer("⏳ Считаю скорость команды и симулирую будущее…")
        try:
            fr = await build_forecast(github, repo)
        except GitHubError as e:
            await wait.edit_text(f"❌ {escape(str(e))}")
            return
        await wait.edit_text(format_forecast(fr, repo))
        if fr.forecast and fr.forecast.remaining > 0:
            png = burndown_chart(fr.history, fr.forecast, repo)
            await target.answer_photo(BufferedInputFile(png, "burndown.png"))

    async def run_changelog(target: Message, repo: str, days: int) -> None:
        wait = await target.answer("⏳ Составляю changelog…")
        try:
            act = await collect_activity(github, repo, days, with_branches=False)
        except GitHubError as e:
            await wait.edit_text(f"❌ {escape(str(e))}")
            return
        title = f"Changelog {repo}: {act.since:%d.%m.%Y} – {act.until:%d.%m.%Y}"
        md = await make_changelog(llm, act.commits, title)
        await wait.delete()
        await target.answer_document(BufferedInputFile(md.encode("utf-8"), "CHANGELOG.md"),
                                     caption=f"Коммитов за {days} дн.: {len(act.commits)}")

    #репозитории
    @router.message(Command("start", "help"))
    async def cmd_help(message: Message):
        await message.answer(HELP)

    @router.message(Command("add_repo"))
    async def cmd_add_repo(message: Message, command: CommandObject):
        repo = parse_repo(command.args)
        if not repo:
            await message.answer("Формат: <code>/add_repo owner/repo</code> или ссылка на GitHub")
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
        repo, days = await pick_repo(message, command, "r")
        if repo:
            await run_report(message, message.chat.id, repo, days or DEFAULT_DAYS)

    @router.message(Command("report_all"))
    async def cmd_report_all(message: Message, command: CommandObject):
        #то же что /report all, но одной командой (в меню тг нельзя команду с пробелом)
        _, days = parse_args(command.args)
        await run_report(message, message.chat.id, ALL, days or DEFAULT_DAYS)

    @router.message(Command("forecast"))
    async def cmd_forecast(message: Message, command: CommandObject):
        repo, _ = await pick_repo(message, command, "f")
        if repo and repo != ALL:
            await run_forecast(message, repo)

    @router.message(Command("changelog"))
    async def cmd_changelog(message: Message, command: CommandObject):
        repo, days = await pick_repo(message, command, "c")
        if repo and repo != ALL:
            await run_changelog(message, repo, days or 30)

    #кнопки под отчётом и выбор репо: r — отчёт, f — прогноз, c — changelog
    @router.callback_query(F.data.regexp(r"^[rfc]:"))
    async def on_action(cb: CallbackQuery):
        cmd, key, days = cb.data.split(":")
        chat_id = cb.message.chat.id
        repo = ALL if key == ALL else find_repo(chat_id, key)
        if not repo:
            await cb.answer("Репозиторий уже удалён из списка, посмотри /repos", show_alert=True)
            return
        await cb.answer()
        if cmd == "r":
            await run_report(cb.message, chat_id, repo, int(days))
        elif cmd == "f":
            await run_forecast(cb.message, repo)
        else:
            await run_changelog(cb.message, repo, int(days))

    #кнопки, если отчёт собирается долго
    @router.callback_query(F.data.startswith("s:"))
    async def on_slow(cb: CallbackQuery):
        chat_id = cb.message.chat.id
        p = pending.get(chat_id)
        if not p or p.task.done():
            await cb.answer("Отчёт уже готов или отменён")
            return
        action = cb.data.split(":")[1]
        if action == "wait":
            await cb.answer("Жду дальше")
            await p.wait_msg.edit_text("⏳ Жду дальше… Пришлю, как только будет готово.")
        elif action == "cancel":
            p.task.cancel()
            pending.pop(chat_id, None)
            await cb.answer("Отменил")
            await p.wait_msg.edit_text("✖ Отчёт отменён")
        elif "text" not in p.progress:
            #данных из гита ещё нет — шаблон собрать не из чего
            await cb.answer("Данные из GitHub ещё собираются, шаблон пока не из чего собрать. "
                            "Попробуй через минуту или подожди", show_alert=True)
        else:
            p.task.cancel()
            pending.pop(chat_id, None)
            await cb.answer()
            await p.wait_msg.delete()
            await deliver(p.target, Report(p.progress["text"], p.progress["charts"], False), p.kb)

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
