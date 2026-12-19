#модели данных
#гит даёт огромный JSON, а мы оставляем только нужные поля
from dataclasses import dataclass, field
from datetime import datetime


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass
class FileChange:
    filename: str
    status: str               # added / modified / removed / renamed
    additions: int
    deletions: int
    patch: str | None = None  # сам diff

@dataclass
class Commit:
    sha: str
    author: str
    date: datetime
    message: str
    url: str
    additions: int = 0
    deletions: int = 0
    files: list[FileChange] = field(default_factory=list)
    branch: str | None = None  #None = основная

    @property
    def title(self) -> str:
        #1 строка сообщения коммита
        return self.message.splitlines()[0] if self.message else ""

    @property
    def short_sha(self) -> str:
        return self.sha[:7]


@dataclass
class Issue:
    number: int
    title: str
    author: str
    state: str                #open / closed
    created_at: datetime
    closed_at: datetime | None
    url: str
    labels: list[str] = field(default_factory=list)


@dataclass
class PullRequest:
    number: int
    title: str
    author: str
    state: str
    created_at: datetime
    merged_at: datetime | None
    closed_at: datetime | None
    url: str
    head: str | None = None  #из какой ветки PR


@dataclass
class RepoActivity:
    #всё что случилось в репозитории за период от since до until
    repo: str
    since: datetime
    until: datetime
    commits: list[Commit]
    issues: list[Issue]
    pulls: list[PullRequest]
    default_branch: str = "main"
    unmerged: list[Commit] = field(default_factory=list)
    recent_commits: list[Commit] = field(default_factory=list)  #за 4 недели (для пульса)

    @property
    def authors(self) -> dict[str, int]:
        #кто сколько коммитов сделал, самые активные сверху
        counts: dict[str, int] = {}
        for c in self.commits:
            counts[c.author] = counts.get(c.author, 0) + 1
        return dict(sorted(counts.items(), key=lambda kv: -kv[1]))

    def _in_period(self, dt: datetime | None) -> bool:
        return dt is not None and self.since <= dt <= self.until

    @property
    def issues_opened(self) -> list[Issue]:
        return [i for i in self.issues if self._in_period(i.created_at)]

    @property
    def issues_closed(self) -> list[Issue]:
        return [i for i in self.issues if self._in_period(i.closed_at)]

    @property
    def prs_opened(self) -> list[PullRequest]:
        return [p for p in self.pulls if self._in_period(p.created_at)]

    @property
    def prs_merged(self) -> list[PullRequest]:
        return [p for p in self.pulls if self._in_period(p.merged_at)]

    @property
    def unmerged_by_branch(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for c in self.unmerged:
            counts[c.branch] = counts.get(c.branch, 0) + 1
        return dict(sorted(counts.items(), key=lambda kv: -kv[1]))


@dataclass
class BranchActivity:
    #1 ветка и чем она отличается от основной
    repo: str
    branch: str
    default_branch: str
    since: datetime
    until: datetime
    commits: list[Commit]        #свои коммиты за период
    ahead: list[Commit]          #нет в основной (за всё время)
    ahead_by: int
    behind_by: int               #чем больше, тем вероятнее конфликты
    files: list[FileChange]
    pr: PullRequest | None = None

    @property
    def is_default(self) -> bool:
        return self.branch == self.default_branch

    @property
    def authors(self) -> dict[str, int]:
        #по коммитам, которых нет в основной
        counts: dict[str, int] = {}
        for c in self.ahead or self.commits:
            counts[c.author] = counts.get(c.author, 0) + 1
        return dict(sorted(counts.items(), key=lambda kv: -kv[1]))

    @property
    def last_commit(self) -> datetime | None:
        dates = [c.date for c in self.ahead + self.commits]
        return max(dates) if dates else None
