# точка входа, запуск: python -m bot
import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from bot import handlers
from bot.config import load_config
from bot.db import Storage
from bot.github_client import GitHubClient
from bot.llm import LLM
from bot.scheduler import ReportScheduler


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = load_config()
    storage = Storage(config.db_path)
    github = GitHubClient(config.github_token)
    llm = LLM(config.llm_api_key, config.llm_base_url, config.llm_model)
    if not llm.enabled:
        logging.warning("LLM не настроена — отчёты будут собираться по шаблону")

    bot = Bot(config.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    scheduler = ReportScheduler(bot, storage, github, llm, config.timezone)
    dp = Dispatcher()
    dp.include_router(handlers.setup(storage, github, llm, scheduler, config.slow_after))
    scheduler.start()

    await bot.set_my_commands([
        BotCommand(command="report", description="Отчёт за неделю"),
        BotCommand(command="report_all", description="Сводный отчёт по всем репо"),
        BotCommand(command="forecast", description="Прогноз, темп и план развития"),
        BotCommand(command="changelog", description="CHANGELOG за период"),
        BotCommand(command="branches", description="Ветки и отчёт по ветке"),
        BotCommand(command="note", description="Записать заметку"),
        BotCommand(command="notes", description="Последние заметки"),
        BotCommand(command="add_repo", description="Добавить репозиторий"),
        BotCommand(command="repos", description="Мои репозитории"),
        BotCommand(command="subscribe", description="Автоотчёт раз в неделю"),
        BotCommand(command="unsubscribe", description="Отключить автоотчёт"),
        BotCommand(command="help", description="Справка"),
    ])

    logging.info("Бот запущен")
    try:
        await dp.start_polling(bot)
    finally:
        await github.close()


if __name__ == "__main__":
    asyncio.run(main())
