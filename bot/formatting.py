#текст ответа для /forecast
import re
from html import escape

from bot.analytics import ForecastResult


def format_forecast(fr: ForecastResult, repo: str) -> str:
    lines = [f"🔮 <b>Прогноз по issues {escape(repo)}</b>",
             "Монте-Карло, 10 000 симуляций: каждую неделю берём случайную прошлую неделю "
             "(сколько открыли и сколько закрыли)\n"]
    f = fr.forecast
    if f is None:
        lines.append(f"Открытых issues: <b>{fr.open_issues}</b>")
        lines.append(f"За последние {fr.weeks_of_history} нед. issues не открывали и не закрывали, прогноз не построить")
        return "\n".join(lines)

    n = len(f.throughput)
    net = f.net_per_week
    trend = "тает" if net < 0 else "растёт" if net > 0 else "стоит на месте"
    lines.append(f"Открыто сейчас: <b>{f.remaining}</b>")
    lines.append(f"За {n} нед.: открывали ~{sum(f.opened) / n:.1f}, закрывали ~{sum(f.throughput) / n:.1f} в неделю")
    lines.append(f"→ бэклог {trend}" + (f" на ~{abs(net):.1f} в неделю" if net else "") + "\n")

    if f.remaining == 0:
        lines.append("Открытых issues нет, всё закрыто 🎉")
    elif f.close_chance >= 0.5:
        lines.append("<b>Когда закроем все открытые</b>")
        for q, label in [(50, "Медиана (50%)"), (80, "С вероятностью 80%"), (95, "С вероятностью 95%")]:
            d = f.percentile_date(q)
            lines.append(f"• {label}: {'больше года' if d is None else f'{d:%d.%m.%Y}'}")
    else:
        lines.append(f"⚠️ При текущем темпе бэклог, скорее всего, не закроется: "
                     f"шанс закрыть всё за год {f.close_chance:.0%}")
    lines.append(f"\nЧерез 4 недели будет открыто: ~{f.open_after(4, 50)} "
                 f"(от {f.open_after(4, 10)} до {f.open_after(4, 90)})")
    return "\n".join(lines)

def strip_html(text: str) -> str:
    #без тегов, для консоли (демо)
    return re.sub(r"</?\w+>", "", text)
