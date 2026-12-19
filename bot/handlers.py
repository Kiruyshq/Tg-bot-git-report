#обработчики команд тг
import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from bot import keyboards
from bot.analytics import build_forecast
from bot.charts import burndown_chart
from bot.db import Storage
from bot.formatting import format_forecast
from bot.future import build_future_report
from bot.github_client import GitHubClient, GitHubError, collect_activity
from bot.keyboards import ALL, rid
from bot.llm import LLM
from bot.report import (Report, build_branch_report, build_full_report, build_summary_report, make_changelog,
                        split_message)
from bot.scheduler import DAY_NAMES, DAYS, ReportScheduler

#owner/repo или любая ссылка на гит (даже с хвостом)
REPO_RE = re.compile(
    r"^(?:(?:https?://)?(?:www\.)?github\.com/)?([\w.-]+)/([\w.-]+?)(?:\.git)?(?:[/?#].*)?$"
)
#ссылка на ветку: …/tree/ветка
TREE_RE = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)/tree/([^?#]+?)/?(?:[?#].*)?$")
DEFAULT_DAYS = 7
BRANCH_DAYS = 30  #ветки живут дольше
RECENT_BRANCHES = 8

SLOW_TEXT = ("⏳ Бот работает долго — возможно, что-то не так с репозиторием или он большой.\n\n"
             "Можно сразу получить шаблонный отчёт без LLM или подождать ещё.")

HELP = (
    "<b>Tg-bot git report</b> — следит за прогрессом проектов на GitHub\n"
    "<i>В [квадратных скобках] — необязательное, скобки писать не нужно</i>\n\n"

    "<b>📁 Репозитории</b>\n"
    "/add_repo — добавить: <code>/add_repo owner/repo</code> или ссылка\n"
    "    пример: <code>/add_repo aiogram/aiogram</code>\n"
    "/repos — список\n"
    "/remove_repo — убрать: <code>/remove_repo owner/repo</code>\n\n"

    "<b>📊 Отчёты</b>\n"
    "/report — отчёт за 7 дней, LLM читает код\n"
    "    формат: <code>/report [repo] [дней]</code>\n"
    "    пример: <code>/report 14</code> или <code>/report aiogram/aiogram 30</code>\n"
    "/report_all — сводка по всем репо (то же что <code>/report all</code>)\n"
    "/forecast — тает бэклог issues или растёт и когда закроем\n"
    "    под ответом кнопка 🔭 — предсказание темпа, планов и рисков (по всем активным веткам)\n"
    "    пример: <code>/forecast aiogram/aiogram</code>\n"
    "/changelog — файл <code>CHANGELOG.md</code>, по умолчанию за 30 дней\n"
    "    пример: <code>/changelog 7</code>\n\n"

    "<b>🌿 Ветки</b>\n"
    "/branches — последние рабочие ветки кнопками (и кнопка «все ветки»), нажми — придёт отчёт\n"
    "/branch — отчёт по ветке, по умолчанию за 30 дней\n"
    "    формат: <code>/branch [repo] ветка [дней]</code>\n"
    "    пример: <code>/branch feature/sound</code> или <code>/branch feature/sound 14</code>\n\n"

    "<b>📝 Заметки</b> — работа, которой нет в git (созвоны, статьи)\n"
    "/note — записать: <code>/note созвон по архитектуре</code>\n"
    "/notes — последние заметки\n\n"

    "<b>🔔 Автоотчёт</b>\n"
    "/subscribe — отчёт каждую неделю, по умолчанию вс в 20:00\n"
    "    формат: <code>/subscribe [день] [час]</code>, дни: пн вт ср чт пт сб вс\n"
    "    пример: <code>/subscribe пт 18</code>\n"
    "/unsubscribe — отключить\n\n"

    "Если репозиторий в чате один, его можно не писать. Если несколько — бот предложит выбрать кнопками"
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
    #отчёт, который собирается (для кнопок «шаблон» / «отменить»)
    task: asyncio.Task
    progress: dict
    wait_msg: Message
    target: Message
    kb: object


async def deliver(target: Message, report: Report, kb=None) -> None:
    #текст от LLM шлём без HTML, чтобы случайный < не сломал сообщение
    #кнопки — к последнему сообщению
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
    pending: dict[int, Pending] = {}
    known: dict[str, str] = {}         #rid → owner/repo для репо не из списка чата

    def find_repo(chat_id: int, key: str) -> str | None:
        repos = {rid(r): r for r in storage.list_repos(chat_id)}
        return repos.get(key) or known.get(key)

    async def pick_repo(message: Message, command: CommandObject, cmd: str) -> tuple[str | None, int | None]:
        #общий разбор аргументов, None иначе
        #репо не указан, а их несколько — кнопки выбора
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
        default = days or (30 if cmd in ("c", "bl") else DEFAULT_DAYS)
        await message.answer("Какой репозиторий?", reply_markup=keyboards.pick_repo(repos, cmd, default))
        return None, None

    #действия (их зовут и команды, и кнопки)

    async def find_branch(repo: str, key: str) -> str | None:
        return next((b for b in await github.get_branches(repo) if rid(b) == key), None)

    async def run_report(target: Message, chat_id: int, repo: str, days: int, branch: str | None = None) -> None:
        repos = storage.list_repos(chat_id)
        if repo == ALL and not repos:
            await target.answer("Сначала добавь репозиторий: <code>/add_repo owner/repo</code>")
            return

        async def make(progress: dict) -> Report:
            if branch:
                return await build_branch_report(github, llm, storage, repo, branch, days, chat_id, progress)
            if repo == ALL:
                return await build_summary_report(github, llm, storage, repos, days, chat_id, progress)
            return await build_full_report(github, llm, storage, repo, days, chat_id, progress)

        if branch:
            wait_text = f"⏳ Читаю ветку {escape(branch)}…"
            kb = keyboards.after_branch(repo, days)
        else:
            wait_text = (f"⏳ Собираю сводный отчёт по {len(repos)} репозиториям…" if repo == ALL
                         else "⏳ Собираю данные и читаю код… Это займёт до минуты.")
            kb = keyboards.after_report(repo, days, several=len(repos) > 1)

        await run_job(target, chat_id, make, wait_text, kb)

    async def run_job(target: Message, chat_id: int, make, wait_text: str, kb) -> None:
        #ждём отчёт, если долго — сообщение и кнопки
        old = pending.get(chat_id)
        if old and not old.task.done():
            await target.answer("⏳ Предыдущий отчёт ещё собирается, подожди или нажми «Отменить»")
            return
        wait = await target.answer(wait_text)
        progress: dict = {}
        task = asyncio.create_task(make(progress))
        p = pending[chat_id] = Pending(task, progress, wait, target, kb)

        done, _ = await asyncio.wait({task}, timeout=slow_after)
        if not done:
            try:
                await wait.edit_text(SLOW_TEXT, reply_markup=keyboards.slow())
            except Exception:
                pass  #сообщение могли уже удалить
        try:
            report = await task
        except asyncio.CancelledError:
            return  #нажали «шаблон» или «отменить»
        except GitHubError as e:
            await wait.edit_text(f"❌ {escape(str(e))}")
            return
        finally:
            if pending.get(chat_id) is p:
                pending.pop(chat_id)
        await wait.delete()
        await deliver(target, report, kb)

    async def run_branches(target: Message, repo: str, days: int, show_all: bool = False) -> None:
        #сначала рабочие ветки без основной, все — по кнопке
        wait = await target.answer("⏳ Смотрю ветки…")
        try:
            default = (await github.get_repo(repo)).get("default_branch") or "main"
            names = await github.get_branches(repo)
            heads = [] if show_all else await github.get_branch_heads(repo)
        except GitHubError as e:
            await wait.edit_text(f"❌ {escape(str(e))}")
            return
        known[rid(repo)] = repo
        if show_all:
            more = f"\nПоказаны первые 30 из {len(names)}" if len(names) > 30 else ""
            await wait.edit_text(f"📋 <b>Все ветки {escape(repo)}</b> ({len(names)}), ⭐ — основная\n"
                                 f"Нажми на ветку — пришлю отчёт за {days} дн.{more}",
                                 reply_markup=keyboards.branches(repo, names, default, days))
            return
        recent = [(b, d) for b, d in heads if b != default][:RECENT_BRANCHES]
        if not recent:
            text = f"🌿 В {escape(repo)} кроме <b>{escape(default)}</b> веток нет"
        else:
            text = (f"🌿 <b>Последние рабочие ветки {escape(repo)}</b>\n"
                    f"Кроме {escape(default)}, свежие сверху. Нажми на ветку — пришлю отчёт за {days} дн.")
        await wait.edit_text(text, reply_markup=keyboards.recent_branches(
            repo, recent, len(names), days, datetime.now(timezone.utc)))

    async def run_forecast(target: Message, repo: str) -> None:
        wait = await target.answer("⏳ Считаю скорость команды и симулирую будущее…")
        try:
            fr = await build_forecast(github, repo)
        except GitHubError as e:
            await wait.edit_text(f"❌ {escape(str(e))}")
            return
        known[rid(repo)] = repo
        kb = keyboards.after_forecast(repo)
        has_chart = fr.forecast is not None and fr.forecast.remaining > 0
        await wait.edit_text(format_forecast(fr, repo), reply_markup=None if has_chart else kb)
        if has_chart:
            png = burndown_chart(fr.history, fr.forecast, repo)
            await target.answer_photo(BufferedInputFile(png, "backlog.png"), reply_markup=kb)

    async def run_future(target: Message, chat_id: int, repo: str) -> None:
        async def make(progress: dict) -> Report:
            return await build_future_report(github, llm, repo, progress)
        await run_job(target, chat_id, make, "⏳ Предсказываю темп, планы и риски по всем активным веткам… Это займёт до минуты.",
                      keyboards.after_future(repo))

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
        #в меню тг нельзя команду с пробелом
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

    #ветки
    @router.message(Command("branches"))
    async def cmd_branches(message: Message, command: CommandObject):
        repo, days = await pick_repo(message, command, "bl")
        if repo and repo != ALL:
            await run_branches(message, repo, days or BRANCH_DAYS)

    @router.message(Command("branch"))
    async def cmd_branch(message: Message, command: CommandObject):
        tokens = (command.args or "").split()
        days = next((int(t) for t in tokens if t.isdigit()), BRANCH_DAYS)
        words = [t for t in tokens if not t.isdigit()]
        repos = storage.list_repos(message.chat.id)
        if not words:
            await message.answer("Формат: <code>/branch имя_ветки [дней]</code>\nСписок веток: /branches")
            return
        if m := TREE_RE.search(words[0]):
            repo, branch = f"{m.group(1)}/{m.group(2)}", m.group(3)
        elif len(words) >= 2:
            repo, branch = parse_repo(words[0]), words[1]
            if not repo:
                await message.answer("Формат: <code>/branch owner/repo имя_ветки [дней]</code>")
                return
        elif parse_repo(words[0]) in repos:
            #написали репо вместо ветки — покажем ветки
            await run_branches(message, parse_repo(words[0]), days)
            return
        else:
            branch = words[0]
            if not repos:
                await message.answer("Сначала добавь репозиторий: <code>/add_repo owner/repo</code>")
                return
            if len(repos) > 1:
                await message.answer(f"В каком репозитории ветка <b>{escape(branch)}</b>?",
                                     reply_markup=keyboards.pick_repo_for_branch(repos, branch, days))
                known.update({rid(branch): branch})
                return
            repo = repos[0]
        known[rid(repo)] = repo
        await run_report(message, message.chat.id, repo, days, branch=branch)

    @router.callback_query(F.data.startswith("bl:"))
    async def on_branch_list(cb: CallbackQuery):
        _, key, days = cb.data.split(":")
        repo = find_repo(cb.message.chat.id, key)
        if not repo:
            await cb.answer("Репозиторий уже удалён из списка, посмотри /repos", show_alert=True)
            return
        await cb.answer()
        await run_branches(cb.message, repo, int(days))

    @router.callback_query(F.data.startswith("ba:"))
    async def on_all_branches(cb: CallbackQuery):
        _, key, days = cb.data.split(":")
        repo = find_repo(cb.message.chat.id, key)
        if not repo:
            await cb.answer("Репозиторий уже удалён из списка, посмотри /repos", show_alert=True)
            return
        await cb.answer()
        await run_branches(cb.message, repo, int(days), show_all=True)

    @router.callback_query(F.data.startswith("b:"))
    async def on_branch(cb: CallbackQuery):
        _, repo_key, branch_key, days = cb.data.split(":")
        chat_id = cb.message.chat.id
        repo = find_repo(chat_id, repo_key)
        if not repo:
            await cb.answer("Репозиторий уже удалён из списка, посмотри /repos", show_alert=True)
            return
        try:
            branch = await find_branch(repo, branch_key) or known.get(branch_key)
        except GitHubError as e:
            await cb.answer(str(e)[:190], show_alert=True)
            return
        if not branch:
            await cb.answer("Такой ветки уже нет, обнови список: /branches", show_alert=True)
            return
        await cb.answer()
        await run_report(cb.message, chat_id, repo, int(days), branch=branch)

    @router.callback_query(F.data.startswith("fu:"))
    async def on_future(cb: CallbackQuery):
        _, key, _ = cb.data.split(":")
        repo = find_repo(cb.message.chat.id, key)
        if not repo:
            await cb.answer("Репозиторий уже удалён из списка, посмотри /repos", show_alert=True)
            return
        await cb.answer()
        await run_future(cb.message, cb.message.chat.id, repo)

    #кнопки: r — отчёт, f — прогноз, c — changelog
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

    #кнопки долгого отчёта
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
