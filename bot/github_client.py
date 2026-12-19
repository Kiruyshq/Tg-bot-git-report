#клиент гит REST API (только чтение)
import asyncio
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import httpx

from bot.models import BranchActivity, Commit, FileChange, Issue, PullRequest, RepoActivity, parse_dt

API_URL = "https://api.github.com"
CACHE_TTL = 300      #кэш на 5 минут
MAX_BRANCHES = 10    #максимум веток кроме основной
MAX_HEADS = 40       #у скольких веток узнаём дату
PULSE_DAYS = 28      #окно для пульса участников


class GitHubError(Exception):
    pass


class GitHubClient:
    def __init__(self, token: str | None = None, transport: httpx.AsyncBaseTransport | None = None,
                 cache_ttl: float = CACHE_TTL):
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "tg-bot-git-report",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._http = httpx.AsyncClient(base_url=API_URL, headers=headers, timeout=30, transport=transport)
        self._cache: dict[str, tuple[float, httpx.Response]] = {}
        self.cache_ttl = cache_ttl

    async def close(self) -> None:
        await self._http.aclose()

    #общий запрос (ошибки)

    async def _get(self, path: str, params: dict | None = None) -> httpx.Response:
        key = path + "?" + "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()))
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[0] < self.cache_ttl:
            return hit[1]
        try:
            resp = await self._http.get(path, params=params)
        except httpx.HTTPError as e:
            raise GitHubError(f"Не удалось связаться с GitHub: {e}") from e

        if resp.status_code == 404:
            raise GitHubError("Репозиторий не найден (или он приватный, а токена нет)")
        if resp.status_code == 401:
            raise GitHubError("GitHub отклонил токен, проверь GITHUB_TOKEN в .env")
        if resp.status_code in (403, 429) and resp.headers.get("X-RateLimit-Remaining") == "0":
            reset = int(resp.headers.get("X-RateLimit-Reset", "0"))
            when = datetime.fromtimestamp(reset, timezone.utc).strftime("%H:%M UTC")
            raise GitHubError(f"Кончился лимит запросов к GitHub, он обновится в {when}. "
                              "С токеном лимит 5000 запросов в час вместо 60")
        if resp.status_code >= 400:
            raise GitHubError(f"GitHub вернул ошибку {resp.status_code}: {resp.text[:200]}")
        if len(self._cache) > 1000:  #чистим старое
            now = time.monotonic()
            self._cache = {k: v for k, v in self._cache.items() if now - v[0] < self.cache_ttl}
        self._cache[key] = (time.monotonic(), resp)
        return resp

    async def _paginate(self, path: str, params: dict | None = None, max_pages: int = 3) -> list[dict]:
        #сборка страниц с гита
        items: list[dict] = []
        params = {**(params or {}), "per_page": 100}
        for page in range(1, max_pages + 1):
            batch = (await self._get(path, {**params, "page": page})).json()
            items.extend(batch)
            if len(batch) < 100:
                break
        return items

    # методы API

    async def get_repo(self, repo: str) -> dict:
        return (await self._get(f"/repos/{repo}")).json()

    async def get_commits(self, repo: str, since: datetime | None = None, until: datetime | None = None,
                          max_pages: int = 3, branch: str | None = None) -> list[Commit]:
        #коммиты от новых к старым! (без branch — только основная ветка)
        params = {}
        if branch:
            params["sha"] = branch
        if since:
            params["since"] = since.isoformat()
        if until:
            params["until"] = until.isoformat()
        raw = await self._paginate(f"/repos/{repo}/commits", params, max_pages)
        return [self._to_commit(c) for c in raw]

    async def get_branches(self, repo: str) -> list[str]:
        return [b["name"] for b in await self._paginate(f"/repos/{repo}/branches", max_pages=1)]

    async def get_branch_heads(self, repo: str, limit: int = MAX_HEADS) -> list[tuple[str, datetime]]:
        #ветки с датой последнего коммита, свежие сверху
        #даты в списке веток нет, поэтому по запросу на ветку
        names = (await self.get_branches(repo))[:limit]

        async def head(branch: str) -> tuple[str, datetime] | None:
            data = (await self._get(f"/repos/{repo}/commits", {"sha": branch, "per_page": 1})).json()
            return (branch, parse_dt(data[0]["commit"]["author"]["date"])) if data else None
        heads = await asyncio.gather(*(head(b) for b in names), return_exceptions=True)
        return sorted([h for h in heads if isinstance(h, tuple)], key=lambda h: h[1], reverse=True)

    async def get_commit_detail(self, repo: str, sha: str) -> Commit:
        #1 коммит целиком
        data = (await self._get(f"/repos/{repo}/commits/{sha}")).json()
        commit = self._to_commit(data)
        stats = data.get("stats") or {}
        commit.additions = stats.get("additions", 0)
        commit.deletions = stats.get("deletions", 0)
        commit.files = [
            FileChange(f["filename"], f.get("status", ""), f.get("additions", 0),
                       f.get("deletions", 0), f.get("patch"))
            for f in data.get("files", [])
        ]
        return commit

    async def get_issues(self, repo: str, since: datetime | None = None, state: str = "all",
                         max_pages: int = 3) -> list[Issue]:
        #тут гит мешает issues и PR в 1 кучу, PR выкидываем
        params = {"state": state}
        if since:
            params["since"] = since.isoformat()
        raw = await self._paginate(f"/repos/{repo}/issues", params, max_pages)
        return [
            Issue(
                number=i["number"], title=i["title"], author=(i.get("user") or {}).get("login", "?"),
                state=i["state"], created_at=parse_dt(i["created_at"]),
                closed_at=parse_dt(i.get("closed_at")), url=i["html_url"],
                labels=[lbl["name"] for lbl in i.get("labels", [])],
            )
            for i in raw if "pull_request" not in i
        ]

    async def get_pulls(self, repo: str, max_pages: int = 2) -> list[PullRequest]:
        raw = await self._paginate(f"/repos/{repo}/pulls",
                                   {"state": "all", "sort": "updated", "direction": "desc"}, max_pages)
        return [
            PullRequest(
                number=p["number"], title=p["title"], author=(p.get("user") or {}).get("login", "?"),
                state=p["state"], created_at=parse_dt(p["created_at"]),
                merged_at=parse_dt(p.get("merged_at")), closed_at=parse_dt(p.get("closed_at")),
                url=p["html_url"], head=(p.get("head") or {}).get("ref"),
            )
            for p in raw
        ]

    async def compare(self, repo: str, base: str, head: str) -> dict:
        #сравнение веток: впереди/позади, коммиты и файлы
        data = (await self._get(f"/repos/{repo}/compare/{quote(base, safe='')}...{quote(head, safe='')}")).json()
        files = [FileChange(f["filename"], f.get("status", ""), f.get("additions", 0),
                            f.get("deletions", 0), f.get("patch")) for f in data.get("files", [])]
        commits = [self._to_commit(c) for c in data.get("commits", [])][::-1]  #переворачиваем в «от новых к старым»
        return {"ahead_by": data.get("ahead_by", 0), "behind_by": data.get("behind_by", 0),
                "commits": commits, "files": files}

    @staticmethod
    def _to_commit(c: dict) -> Commit:
        info = c["commit"]
        #login есть если автор привязан к гиту, иначе берём имя из гита
        author = (c.get("author") or {}).get("login") or info["author"]["name"]
        return Commit(sha=c["sha"], author=author, date=parse_dt(info["author"]["date"]),
                      message=info["message"], url=c["html_url"])


async def collect_activity(gh: GitHubClient, repo: str, days: int, with_branches: bool = True) -> RepoActivity:
    #собираем всё что было в репозитории за последние дней
    #до минуты, иначе кэш не срабатывает
    until = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    since = until - timedelta(days=days)
    info = await gh.get_repo(repo)
    default = info.get("default_branch") or "main"

    #сразу 4 недели: и на отчёт, и на пульс
    recent = await gh.get_commits(repo, min(since, until - timedelta(days=PULSE_DAYS)), until)
    commits = [c for c in recent if c.date >= since]
    issues = await gh.get_issues(repo, since)
    pulls = await gh.get_pulls(repo)

    unmerged = await collect_unmerged(gh, repo, default, {c.sha for c in recent}, since, until) \
        if with_branches else []
    return RepoActivity(repo, since, until, commits, issues, pulls,
                        default_branch=default, unmerged=unmerged, recent_commits=recent)


async def collect_unmerged(gh: GitHubClient, repo: str, default: str, known: set[str],
                           since: datetime, until: datetime) -> list[Commit]:
    #коммиты других веток, которых нет в основной (сверяем по sha)
    #веток до 10 — читаем все, больше — только 10 самых активных
    branches = [b for b in await gh.get_branches(repo) if b != default]
    if len(branches) > MAX_BRANCHES:
        heads = await gh.get_branch_heads(repo)
        branches = [b for b, last in heads if b != default and last >= since][:MAX_BRANCHES]
    per_branch = await asyncio.gather(
        *(gh.get_commits(repo, since, until, max_pages=1, branch=b) for b in branches),
        return_exceptions=True,  #1 сломанная ветка не роняет остальные
    )
    seen, result = set(known), []
    for branch, commits in zip(branches, per_branch):
        if isinstance(commits, Exception):
            continue
        for c in commits:
            if c.sha not in seen:
                seen.add(c.sha)
                c.branch = branch
                result.append(c)
    return result


async def collect_branch(gh: GitHubClient, repo: str, branch: str, days: int) -> BranchActivity:
    until = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    since = until - timedelta(days=days)
    default = (await gh.get_repo(repo)).get("default_branch") or "main"
    if branch not in await gh.get_branches(repo):
        raise GitHubError(f"Ветка «{branch}» не найдена в {repo}. Посмотри /branches")

    ahead, ahead_by, behind_by, files = [], 0, 0, []
    if branch == default:
        commits = await gh.get_commits(repo, since, until)
    else:
        cmp = await gh.compare(repo, default, branch)
        ahead, ahead_by, behind_by, files = cmp["commits"], cmp["ahead_by"], cmp["behind_by"], cmp["files"]
        for c in ahead:
            c.branch = branch
        #только свои коммиты ветки, без истории main
        commits = [c for c in ahead if c.date >= since]

    #PR из ветки: открытый, иначе самый свежий
    prs = [p for p in await gh.get_pulls(repo) if p.head == branch]
    pr = next((p for p in prs if p.state == "open"), prs[0] if prs else None)
    return BranchActivity(repo, branch, default, since, until, commits, ahead, ahead_by, behind_by, files, pr)
