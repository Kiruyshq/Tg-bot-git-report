#настройки бота
import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Config:
    bot_token: str
    db_path: str
    github_token: str | None
    llm_api_key: str | None
    llm_base_url: str | None
    llm_model: str
    timezone: str
    slow_after: int  #через сколько секунд сказать, что отчёт собирается долго


def load_config() -> Config:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN не задан. Скопируй .env.example в .env и вставь токен от @BotFather")
    return Config(
        bot_token=token,
        db_path=os.getenv("DB_PATH", "chronicle.db"),
        github_token=os.getenv("GITHUB_TOKEN") or None,
        llm_api_key=os.getenv("LLM_API_KEY") or None,
        llm_base_url=os.getenv("LLM_BASE_URL") or None,
        llm_model=os.getenv("LLM_MODEL") or "gpt-4o-mini",
        timezone=os.getenv("TZ_NAME") or "Europe/Moscow",
        slow_after=int(os.getenv("SLOW_REPORT_SECONDS") or 60),
    )
