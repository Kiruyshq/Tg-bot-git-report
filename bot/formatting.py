#текст ответа для /forecast
import re
from html import escape

from bot.analytics import ForecastResult


def format_forecast(fr: ForecastResult, repo: str) -> str:
    lines = [f"🔮 <b>Прогноз по issues {escape(repo)}</b>",
             "Метод: Монте-Карло, 10 000 симуляций по недельной скорости команды\n"]
    f = fr.forecast
    if fr.open_issues == 0:
        lines.append("Открытых issues нет, всё закрыто 🎉")
        return "\n".join(lines)
    if f is None:
        lines.append(f"Открытых issues: <b>{fr.open_issues}</b>")
        lines.append(f"За последние {fr.weeks_of_history} нед. не закрыто ни одной задачи, прогноз не построить")
        return "\n".join(lines)

    avg = sum(f.throughput) / len(f.throughput)
    lines.append(f"Открытых issues: <b>{f.remaining}</b>")
    lines.append(f"Скорость: ~{avg:.1f} закрытых в неделю (за {len(f.throughput)} нед.)\n")
    lines.append("<b>Когда закроем все открытые</b>")
    for q, label in [(50, "Медиана (50%)"), (80, "С вероятностью 80%"), (95, "С вероятностью 95%")]:
        d = f.percentile_date(q)
        lines.append(f"• {label}: {'больше 2 лет' if d is None else f'{d:%d.%m.%Y}'}")
    return "\n".join(lines)


def strip_html(text: str) -> str:
    #убираем <b> и прочие теги, чтобы печатать в консоль (демо)
    return re.sub(r"</?\w+>", "", text)
