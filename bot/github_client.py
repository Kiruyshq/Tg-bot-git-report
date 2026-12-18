#клиент GitHub REST API (только чтение)
from datetime import datetime, timedelta, timezone

import httpx

from bot.models import Commit, FileChange, Issue, PullRequest, RepoActivity, parse_dt

API_URL = "https://api.github.com"


class GitHubError(Exception):
    pass


class GitHubClient:
    def __init__(self, token: str | None = None, transport: httpx.AsyncBaseTransport | None = None):
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "tg-bot-git-report",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._http = httpx.AsyncClient(base_url=API_URL, headers=headers, timeout=30, transport=transport)

    async def close(self) -> None:
        await self._http.aclose()

    #общий запрос (ошибки)

    async def _get(self, path: str, params: dict | None = None) -> httpx.Response:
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
                          max_pages: int = 3) -> list[Commit]:
        #коммиты от новых к старым!
        params = {}
        if since:
            params["since"] = since.isoformat()
        if until:
            params["until"] = until.isoformat()
        raw = await self._paginate(f"/repos/{repo}/commits", params, max_pages)
        return [self._to_commit(c) for c in raw]

    async def get_commit_detail(self, repo: str, sha: str) -> Commit:
        #один коммит целиком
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
        #тут GitHub мешает issues и PR в одну кучу, PR выкидываем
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
                url=p["html_url"],
            )
            for p in raw
        ]

    @staticmethod
    def _to_commit(c: dict) -> Commit:
        info = c["commit"]
        #login есть если автор привязан к GitHub, иначе берём имя из git
        author = (c.get("author") or {}).get("login") or info["author"]["name"]
        return Commit(sha=c["sha"], author=author, date=parse_dt(info["author"]["date"]),
                      message=info["message"], url=c["html_url"])


async def collect_activity(gh: GitHubClient, repo: str, days: int) -> RepoActivity:
    #собираем всё что было в репозитории за последние дней
    until = datetime.now(timezone.utc)
    since = until - timedelta(days=days)
    commits = await gh.get_commits(repo, since, until)
    issues = await gh.get_issues(repo, since)
    pulls = await gh.get_pulls(repo)
    return RepoActivity(repo, since, until, commits, issues, pulls)
