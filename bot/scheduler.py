#автоотчёт: раз в неделю бот сам присылает отчёт в чат
import logging

from aiogram import Bot
from aiogram.types import BufferedInputFile
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from bot.db import Storage
from bot.github_client import GitHubClient, GitHubError
from bot.llm import LLM
from bot.report import build_full_report, split_message

log = logging.getLogger(__name__)

DAYS = {"пн": "mon", "вт": "tue", "ср": "wed", "чт": "thu", "пт": "fri", "сб": "sat", "вс": "sun"}
DAY_NAMES = {v: k for k, v in DAYS.items()}


class ReportScheduler:
    def __init__(self, bot: Bot, storage: Storage, github: GitHubClient, llm: LLM, timezone: str):
        self.bot, self.storage, self.github, self.llm = bot, storage, github, llm
        self.scheduler = AsyncIOScheduler(timezone=timezone)

    def start(self) -> None:
        #поднимаем подписки из базы, так после перезапуска бота расписание не теряется
        for sub in self.storage.list_subscriptions():
            self._add_job(sub["chat_id"], sub["day_of_week"], sub["hour"])
        self.scheduler.start()
        log.info("Планировщик запущен, подписок: %d", len(self.scheduler.get_jobs()))

    def subscribe(self, chat_id: int, day_of_week: str, hour: int) -> None:
        self.storage.set_subscription(chat_id, day_of_week, hour)
        self._add_job(chat_id, day_of_week, hour)

    def unsubscribe(self, chat_id: int) -> bool:
        removed = self.storage.delete_subscription(chat_id)
        if self.scheduler.get_job(self._job_id(chat_id)):
            self.scheduler.remove_job(self._job_id(chat_id))
        return removed

    @staticmethod
    def _job_id(chat_id: int) -> str:
        return f"report-{chat_id}"

    def _add_job(self, chat_id: int, day_of_week: str, hour: int) -> None:
        #CronTrigger
        self.scheduler.add_job(
            self.send_reports, CronTrigger(day_of_week=day_of_week, hour=hour, minute=0),
            args=[chat_id], id=self._job_id(chat_id), replace_existing=True,
        )

    async def send_reports(self, chat_id: int) -> None:
        #задача по расписанию: отчёт по каждому репозиторию чата
        for repo in self.storage.list_repos(chat_id):
            try:
                report = await build_full_report(self.github, self.llm, self.storage, repo, 7, chat_id)
                for chunk in split_message(report.text):
                    await self.bot.send_message(chat_id, chunk, parse_mode=None)
                for name, png in report.charts:
                    await self.bot.send_photo(chat_id, BufferedInputFile(png, name))
            except GitHubError as e:
                await self.bot.send_message(chat_id, f"Не удалось собрать отчёт по {repo}: {e}", parse_mode=None)
            except Exception:  #из-за одного чата планировщик не падает
                log.exception("Ошибка автоотчёта для чата %s", chat_id)
