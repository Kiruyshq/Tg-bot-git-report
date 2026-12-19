#демо-режим без интернета: python -m bot.demo
#гит подменяется фейком, данные выдуманные (на защите без сети и в тестах)
import argparse
import asyncio
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

DEMO_REPO = "demo/tableverse"

TITLES = ["feat: фазы ночь и день", "fix: двойное голосование", "добавил раздачу ролей",
          "refactor: вынес состояние игры", "docs: README", "test: тесты голосования",
          "upd", "Add sound effects", "исправил баг с таймером"]
#файлы в коммитах (для «чаще всего меняются» и bus factor)
#game/sound.py трогает только aidar
FILES = [("game/state.py", "+    # TODO: сохранять результаты партий\n"),
         ("game/roles.py", ""),
         ("game/vote.py", "+    # FIXME: ничья при голосовании\n"),
         ("game/state.py", ""),
         ("README.md", "")]
DIFF = ("@@ -1,3 +1,8 @@\n+def assign_roles(players):\n+    roles = make_roles(len(players))\n"
        "+    random.shuffle(roles)\n+    return dict(zip(players, roles))\n")


def _iso(d: datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def _commit(rnd: random.Random, repo: str, author: str, date: datetime, title: str | None = None) -> dict:
    sha = f"{rnd.getrandbits(160):040x}"
    return {"sha": sha, "html_url": f"https://github.com/{repo}/commit/{sha}", "author": {"login": author},
            "commit": {"message": title or rnd.choice(TITLES), "author": {"name": author, "date": _iso(date)}}}


def build_data(now: datetime | None = None, seed: int = 1) -> dict:
    #seed — данные всегда одинаковые
    now = now or datetime.now(timezone.utc)
    rnd = random.Random(seed)
    repo = DEMO_REPO

    #main: 9 недель коммитов, раньше реже (для тренда)
    #partner пропал на последние 10 дней (для пульса)
    main = []
    for day in range(63):
        for _ in range(rnd.randint(0, 3 if day < 35 else 1)):
            author = "aidar" if day < 10 or rnd.random() < 0.5 else "partner"
            main.append(_commit(rnd, repo, author, now - timedelta(days=day, hours=rnd.randint(1, 20))))
    main.sort(key=lambda c: c["commit"]["author"]["date"], reverse=True)

    #feature/sound: 2 коммита, которых нет в main
    feature = [_commit(rnd, repo, "aidar", now - timedelta(days=d), t)
               for d, t in [(1, "звук ночной фазы"), (2, "загрузка звуков из папки")]]
    old = [_commit(rnd, repo, "partner", now - timedelta(days=40), "пробовал websocket")]

    issues = []
    for k in range(1, 30):
        created = now - timedelta(days=rnd.randint(5, 80))
        closed = created + timedelta(days=rnd.randint(1, 10)) if k % 3 else None
        if closed and closed > now:
            closed = None
        issues.append({"number": k, "title": f"Задача {k}", "user": {"login": "aidar"},
                       "state": "closed" if closed else "open", "created_at": _iso(created),
                       "closed_at": _iso(closed) if closed else None, "updated_at": _iso(closed or created),
                       "html_url": f"https://github.com/{repo}/issues/{k}", "labels": []})

    pulls = [
        {"number": 101, "title": "Раздача ролей", "created_at": now - timedelta(days=4),
         "merged_at": now - timedelta(days=3, hours=6), "head": "feature/roles"},
        {"number": 102, "title": "Таймер раунда", "created_at": now - timedelta(days=3),
         "merged_at": now - timedelta(days=2, hours=20), "head": "feature/timer"},
        {"number": 103, "title": "Звуковые эффекты", "created_at": now - timedelta(days=12), "merged_at": None,
         "head": "feature/sound"},
    ]
    pulls = [{"number": p["number"], "title": p["title"], "user": {"login": "aidar"}, "head": {"ref": p["head"]},
              "state": "closed" if p["merged_at"] else "open", "created_at": _iso(p["created_at"]),
              "merged_at": _iso(p["merged_at"]) if p["merged_at"] else None,
              "closed_at": _iso(p["merged_at"]) if p["merged_at"] else None,
              "html_url": f"https://github.com/{repo}/pull/{p['number']}"} for p in pulls]
    return {"now": now, "main": main, "feature": feature, "old": old, "issues": issues, "pulls": pulls}


def make_transport(data: dict | None = None, counter: list | None = None) -> httpx.MockTransport:
    #фейковый гит: те же адреса, что у настоящего, одни данные для любого репо
    #counter считает запросы (для теста кэша)
    data = data or build_data()

    def page_of(items: list, params) -> list:
        page, size = int(params.get("page", 1)), int(params.get("per_page", 100))
        return items[(page - 1) * size: page * size]

    def handler(request: httpx.Request) -> httpx.Response:
        if counter is not None:
            counter.append(str(request.url))
        parts = request.url.path.strip("/").split("/")
        params = request.url.params
        if len(parts) < 3 or parts[0] != "repos":
            return httpx.Response(404, json={"message": "Not Found"})
        repo, rest = f"{parts[1]}/{parts[2]}", parts[3:]
        if parts[1] == "nobody":
            return httpx.Response(404, json={"message": "Not Found"})

        if not rest:
            return httpx.Response(200, json={"full_name": repo, "description": "Демо-репозиторий",
                                             "default_branch": "main",
                                             "created_at": _iso(data["now"] - timedelta(days=100))})
        if rest == ["branches"]:
            #dev — без своих коммитов
            #old/experiment — заброшена 40 дней назад
            return httpx.Response(200, json=[{"name": "main"}, {"name": "dev"}, {"name": "feature/sound"},
                                             {"name": "old/experiment"}])
        if rest[0] == "compare":
            from urllib.parse import unquote
            base, head = unquote("/".join(rest[1:])).split("...")
            if head == "feature/sound":
                files = [{"filename": "game/sound.py", "status": "added", "additions": 40, "deletions": 0,
                          "patch": "+def play_night():\n+    load('night.mp3').play()\n"},
                         {"filename": "assets/night.mp3", "status": "added", "additions": 0, "deletions": 0}]
                return httpx.Response(200, json={"ahead_by": 2, "behind_by": 5, "files": files,
                                                 "commits": data["feature"][::-1]})
            if head == "old/experiment":
                return httpx.Response(200, json={"ahead_by": 1, "behind_by": 60, "files": [], "commits": data["old"]})
            return httpx.Response(200, json={"ahead_by": 0, "behind_by": 3, "files": [], "commits": []})
        if rest == ["commits"]:
            sha = params.get("sha")
            if sha == "old/experiment":
                commits = data["old"]
            elif sha == "feature/sound":
                commits = data["feature"] + data["main"]
            else:
                commits = data["main"]
            since, until = params.get("since"), params.get("until")
            commits = [c for c in commits
                       if (not since or c["commit"]["author"]["date"] >= since[:19])
                       and (not until or c["commit"]["author"]["date"] <= until[:19] + "Z")]
            return httpx.Response(200, json=page_of(commits, params))
        if rest[0] == "commits" and len(rest) == 2:
            c = next((c for c in data["main"] + data["feature"] + data["old"] if c["sha"] == rest[1]), None)
            if not c:
                return httpx.Response(404)
            if c["author"]["login"] == "aidar" and int(c["sha"][:6], 16) % 3 == 0:
                name, extra = "game/sound.py", ""
            else:
                name, extra = FILES[int(c["sha"][:6], 16) % len(FILES)]
            return httpx.Response(200, json={**c, "stats": {"additions": 6, "deletions": 1}, "files": [
                {"filename": name, "status": "modified", "additions": 6, "deletions": 1, "patch": DIFF + extra},
                {"filename": "poetry.lock", "status": "modified", "additions": 500, "deletions": 400, "patch": "..."},
            ]})
        if rest == ["issues"]:
            state, since = params.get("state", "open"), params.get("since")
            items = [i for i in data["issues"] if (state == "all" or i["state"] == state)
                     and (not since or i["updated_at"] >= since[:19])]
            return httpx.Response(200, json=page_of(items, params))
        if rest == ["pulls"]:
            return httpx.Response(200, json=page_of(data["pulls"], params))
        return httpx.Response(404, json={"message": "Not Found"})

    return httpx.MockTransport(handler)


async def run(args) -> None:
    from dotenv import load_dotenv

    from bot.analytics import build_forecast
    from bot.charts import burndown_chart
    from bot.db import Storage
    from bot.formatting import format_forecast, strip_html
    from bot.github_client import GitHubClient
    from bot.llm import LLM
    from bot.future import build_future_report
    from bot.report import build_branch_report, build_full_report, build_summary_report

    load_dotenv()
    import os
    #без --llm вообще без сети
    llm = LLM(os.getenv("LLM_API_KEY") or None, os.getenv("LLM_BASE_URL") or None,
              os.getenv("LLM_MODEL") or "gpt-4o-mini") if args.llm else LLM(None, None, "")
    gh = GitHubClient(transport=make_transport())
    storage = Storage(":memory:")
    storage.add_note(0, "Айдар", "готовлю доклад по лабе")
    out = Path("out")
    out.mkdir(exist_ok=True)
    try:
        if args.future:
            report = await build_future_report(gh, llm, DEMO_REPO)
        elif args.branch:
            report = await build_branch_report(gh, llm, storage, DEMO_REPO, args.branch, 30, 0)
        elif args.all:
            report = await build_summary_report(gh, llm, storage, [DEMO_REPO, "demo/osm-research"], 7, 0)
        else:
            report = await build_full_report(gh, llm, storage, DEMO_REPO, 7, 0)
        print(report.text)
        for name, png in report.charts:
            (out / name).write_bytes(png)

        print("\n" + "─" * 50 + "\n")
        fr = await build_forecast(gh, DEMO_REPO)
        print(strip_html(format_forecast(fr, DEMO_REPO)))
        if fr.forecast and fr.forecast.remaining > 0:
            (out / "burndown.png").write_bytes(burndown_chart(fr.history, fr.forecast, DEMO_REPO))
        print(f"\nГрафики лежат в {out.resolve()}")
    finally:
        await gh.close()


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  #эмодзи в консоли винды
    parser = argparse.ArgumentParser(description="Демо Tg-bot git report без интернета")
    parser.add_argument("--all", action="store_true", help="сводный отчёт по двум демо-репо")
    parser.add_argument("--llm", action="store_true", help="использовать LLM из .env (например Ollama)")
    parser.add_argument("--branch", help="отчёт по ветке демо-репо: main, dev или feature/sound")
    parser.add_argument("--future", action="store_true", help="предсказание темпа, планов и рисков")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
