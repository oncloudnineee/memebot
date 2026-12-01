"""X (Twitter) post search: twitterapi.io (default) or the official X API v2.

Every request is checked against a hard daily USD cap BEFORE it is sent, using the
worst-case cost of a full page, and the actual cost is recorded afterwards.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from ..config import XConfig
from ..db import Database, utc_day
from ..http import HttpClient, HttpError
from ..logutil import log_event

log = logging.getLogger("memebot.x")


@dataclass
class Author:
    id: str
    username: str
    followers: int | None
    created_at: float | None  # unix seconds; None = unknown (treated as a brand-new account)


@dataclass
class Post:
    id: str
    text: str
    created_at: float | None
    author: Author
    likes: int = 0
    reposts: int = 0
    replies: int = 0
    quotes: int = 0
    urls: list[str] = field(default_factory=list)
    is_repost: bool = False

    @property
    def engagement(self) -> int:
        return self.likes + 2 * self.reposts + self.replies + self.quotes


class XBudgetExceeded(Exception):
    pass


class XUnavailable(Exception):
    pass


def _int(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return None


def parse_x_date(value: Any) -> float | None:
    """Parse 'Tue Dec 10 07:00:30 +0000 2024' or ISO-8601 into unix seconds."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.strptime(value, "%a %b %d %H:%M:%S %z %Y").timestamp()
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


class XSpendGuard:
    def __init__(self, db: Database, cap_usd: float, provider: str, clock: Callable[[], float] = time.time):
        self.db = db
        self.cap_usd = cap_usd
        self.provider = provider
        self.clock = clock

    def spent_today(self) -> float:
        return self.db.x_spend_on(utc_day(self.clock()))

    def remaining(self) -> float:
        return max(0.0, self.cap_usd - self.spent_today())

    def cap_hit(self) -> bool:
        return self.spent_today() >= self.cap_usd - 1e-9

    def ensure(self, worst_case_cost: float) -> None:
        if self.spent_today() + worst_case_cost > self.cap_usd + 1e-12:
            raise XBudgetExceeded(
                f"X daily cap ${self.cap_usd:.2f} would be exceeded (spent ${self.spent_today():.4f})"
            )

    def record(self, purpose: str, requests: int, posts: int, users: int, cost: float) -> None:
        self.db.record_x_spend(ts=self.clock(), provider=self.provider, purpose=purpose, requests=requests,
                               posts=posts, users=users, cost_usd=cost)


class XSearchClient:
    provider = "base"

    def __init__(self, http: HttpClient, cfg: XConfig, guard: XSpendGuard, base_url: str, api_key: str,
                 clock: Callable[[], float] = time.time):
        self.http = http
        self.cfg = cfg
        self.guard = guard
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.clock = clock

    async def search(self, query: str, since_ts: float, max_pages: int, purpose: str) -> list[Post]:
        raise NotImplementedError


# --------------------------------------------------------------------------- twitterapi.io


def parse_twitterapi_tweet(t: Any) -> Post | None:
    if not isinstance(t, dict):
        return None
    tid, text = t.get("id"), t.get("text")
    if not tid or not isinstance(text, str):
        return None
    a = t.get("author") if isinstance(t.get("author"), dict) else {}
    author_id = str(a.get("id") or a.get("userName") or "")
    if not author_id:
        return None
    entities = t.get("entities") if isinstance(t.get("entities"), dict) else {}
    urls = [
        u["expanded_url"] for u in (entities.get("urls") or [])
        if isinstance(u, dict) and isinstance(u.get("expanded_url"), str)
    ]
    return Post(
        id=str(tid),
        text=text,
        created_at=parse_x_date(t.get("createdAt")),
        author=Author(
            id=author_id,
            username=str(a.get("userName") or ""),
            followers=_int(a.get("followers")),
            created_at=parse_x_date(a.get("createdAt")),
        ),
        likes=_int(t.get("likeCount")) or 0,
        reposts=_int(t.get("retweetCount")) or 0,
        replies=_int(t.get("replyCount")) or 0,
        quotes=_int(t.get("quoteCount")) or 0,
        urls=urls,
        is_repost=bool(t.get("retweeted_tweet")) or text.startswith("RT @"),
    )


class TwitterApiIoClient(XSearchClient):
    """GET {base}/twitter/tweet/advanced_search (header X-API-Key, params query/queryType/cursor)."""

    provider = "twitterapi_io"

    async def search(self, query: str, since_ts: float, max_pages: int, purpose: str) -> list[Post]:
        q = f"({query}) since_time:{int(since_ts)}"
        cursor = ""
        posts: list[Post] = []
        seen: set[str] = set()
        per_post = self.cfg.twitterapi_io_cost_per_post_usd
        min_cost = self.cfg.twitterapi_io_min_cost_per_request_usd
        for _ in range(max(1, max_pages)):
            self.guard.ensure(max(self.cfg.twitterapi_io_page_size * per_post, min_cost))
            data = await self.http.get_json(
                f"{self.base_url}/twitter/tweet/advanced_search",
                params={"query": q, "queryType": "Latest", "cursor": cursor},
                headers={"X-API-Key": self.api_key},
                label="twitterapi.io search",
            )
            tweets = data.get("tweets") if isinstance(data, dict) else None
            if not isinstance(tweets, list):
                tweets = []
            self.guard.record(purpose, 1, len(tweets), 0, max(len(tweets) * per_post, min_cost))
            oldest = None
            for t in tweets:
                p = parse_twitterapi_tweet(t)
                if p and p.id not in seen and not p.is_repost:
                    seen.add(p.id)
                    posts.append(p)
                if p and p.created_at is not None:
                    oldest = p.created_at if oldest is None else min(oldest, p.created_at)
            nxt = data.get("next_cursor") if isinstance(data, dict) else None
            if not (isinstance(data, dict) and data.get("has_next_page") and nxt):
                break
            if oldest is not None and oldest < since_ts:
                break
            cursor = nxt
        return posts


# --------------------------------------------------------------------------- official X API v2


def parse_x_official(data: Any) -> tuple[list[Post], int]:
    """Return (posts, number_of_user_objects) from a /2/tweets/search/recent response."""
    if not isinstance(data, dict):
        return [], 0
    includes = data.get("includes") if isinstance(data.get("includes"), dict) else {}
    users: dict[str, dict] = {}
    for u in includes.get("users") or []:
        if isinstance(u, dict) and u.get("id"):
            users[str(u["id"])] = u
    posts: list[Post] = []
    for t in data.get("data") or []:
        if not isinstance(t, dict) or not t.get("id") or not isinstance(t.get("text"), str):
            continue
        aid = str(t.get("author_id") or "")
        if not aid:
            continue
        u = users.get(aid, {})
        upm = u.get("public_metrics") if isinstance(u.get("public_metrics"), dict) else {}
        pm = t.get("public_metrics") if isinstance(t.get("public_metrics"), dict) else {}
        ents = t.get("entities") if isinstance(t.get("entities"), dict) else {}
        urls = [x["expanded_url"] for x in ents.get("urls") or []
                if isinstance(x, dict) and isinstance(x.get("expanded_url"), str)]
        text = t["text"]
        posts.append(Post(
            id=str(t["id"]),
            text=text,
            created_at=parse_x_date(t.get("created_at")),
            author=Author(id=aid, username=str(u.get("username") or ""),
                          followers=_int(upm.get("followers_count")), created_at=parse_x_date(u.get("created_at"))),
            likes=_int(pm.get("like_count")) or 0,
            reposts=_int(pm.get("repost_count")) or _int(pm.get("retweet_count")) or 0,
            replies=_int(pm.get("reply_count")) or 0,
            quotes=_int(pm.get("quote_count")) or 0,
            urls=urls,
            is_repost=text.startswith("RT @"),
        ))
    return posts, len(users)


class XOfficialClient(XSearchClient):
    """GET {base}/2/tweets/search/recent with a Bearer token."""

    provider = "x_official"

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.fields_param = "tweet.fields"  # switches to post.fields if the API rejects this name

    async def search(self, query: str, since_ts: float, max_pages: int, purpose: str) -> list[Post]:
        n = min(100, max(10, self.cfg.x_official_max_results))
        now = self.clock()
        start = max(since_ts, now - 7 * 86400 + 120)
        base_params: dict[str, Any] = {
            "query": f"({query}) -is:retweet",
            "max_results": n,
            "start_time": datetime.fromtimestamp(start, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "expansions": "author_id",
            "user.fields": "created_at,public_metrics,username",
        }
        worst = n * (self.cfg.x_official_cost_per_post_usd + self.cfg.x_official_cost_per_user_usd)
        posts: list[Post] = []
        seen: set[str] = set()
        next_token: str | None = None
        pages = 0
        switched = False
        while pages < max(1, max_pages):
            params = dict(base_params)
            params[self.fields_param] = "created_at,public_metrics,entities,author_id"
            if next_token:
                params["next_token"] = next_token
            self.guard.ensure(worst)
            try:
                data = await self.http.get_json(
                    f"{self.base_url}/2/tweets/search/recent", params=params,
                    headers={"Authorization": f"Bearer {self.api_key}"}, label="x.com search",
                )
            except HttpError as exc:
                if exc.status == 400 and not switched and self.fields_param in (exc.body or ""):
                    self.fields_param = "post.fields" if self.fields_param == "tweet.fields" else "tweet.fields"
                    switched = True
                    log_event(log, "x_fields_param_switched", logging.WARNING, param=self.fields_param)
                    continue
                raise
            pages += 1
            page_posts, n_users = parse_x_official(data)
            cost = (len(page_posts) * self.cfg.x_official_cost_per_post_usd
                    + n_users * self.cfg.x_official_cost_per_user_usd)
            self.guard.record(purpose, 1, len(page_posts), n_users, cost)
            for p in page_posts:
                if p.id not in seen and not p.is_repost:
                    seen.add(p.id)
                    posts.append(p)
            meta = data.get("meta") if isinstance(data, dict) and isinstance(data.get("meta"), dict) else {}
            next_token = meta.get("next_token")
            if not next_token:
                break
        return posts


def make_x_client(provider: str, http: HttpClient, cfg: XConfig, guard: XSpendGuard, *, base_twitterapi: str,
                  base_x: str, twitterapi_key: str | None, x_bearer: str | None,
                  clock: Callable[[], float] = time.time) -> XSearchClient | None:
    if provider == "twitterapi_io":
        return TwitterApiIoClient(http, cfg, guard, base_twitterapi, twitterapi_key, clock) if twitterapi_key else None
    if provider == "x_official":
        return XOfficialClient(http, cfg, guard, base_x, x_bearer, clock) if x_bearer else None
    return None
