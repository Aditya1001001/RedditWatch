"""Tests for the Arctic Shift collector and its place as the primary source."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.collectors import arctic_shift
from app.collectors.arctic_shift import ArcticShiftCollector, ArcticShiftError
from app.collectors.reddit import RedditCollector


def _post(pid: str, ts: int, **extra) -> dict:
    return {
        "id": pid,
        "title": f"Post {pid}",
        "selftext": "body",
        "is_self": True,
        "author": "someone",
        "score": 3,
        "num_comments": 1,
        "permalink": f"/r/SaaS/comments/{pid}/x/",
        "created_utc": ts,
        **extra,
    }


def _collector_with_transport(handler) -> ArcticShiftCollector:
    collector = ArcticShiftCollector(request_delay=0)
    collector._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return collector


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def _instant(_seconds):
        return None
    monkeypatch.setattr(arctic_shift.asyncio, "sleep", _instant)


async def test_window_pages_until_exhausted_and_dedupes_boundary(monkeypatch):
    monkeypatch.setattr(arctic_shift, "PAGE_SIZE", 3)
    pages = [
        [_post("a", 100), _post("b", 101), _post("c", 102)],
        # Cursor steps back a second, so "c" repeats and must be dropped.
        [_post("c", 102), _post("d", 102), _post("e", 103)],
        [_post("e", 103), _post("f", 104)],
    ]
    seen_params = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.append(dict(request.url.params))
        return httpx.Response(200, json={"data": pages[len(seen_params) - 1]})

    collector = _collector_with_transport(handler)
    posts = await collector.collect_posts_window(
        "SaaS", datetime.fromtimestamp(50, tz=timezone.utc)
    )

    assert [p.id for p in posts] == ["a", "b", "c", "d", "e", "f"]
    assert seen_params[0]["sort"] == "asc"
    assert seen_params[0]["after"] == "50"
    assert seen_params[1]["after"] == "101"  # last ts 102 minus one
    assert all(p.subreddit == "saas" for p in posts)


async def test_window_skips_stickied_and_removed_posts():
    items = [
        _post("a", 100),
        _post("b", 101, stickied=True),
        _post("c", 102, removed_by_category="moderator"),
    ]

    def handler(request):
        return httpx.Response(200, json={"data": items})

    collector = _collector_with_transport(handler)
    posts = await collector.collect_posts_window(
        "SaaS", datetime.now(timezone.utc) - timedelta(days=1)
    )
    assert [p.id for p in posts] == ["a"]


async def test_get_retries_on_in_body_timeout_then_succeeds():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json={"data": None, "error": "Timeout. Maybe slow down a bit"})
        return httpx.Response(200, json={"data": [_post("a", 100)]})

    collector = _collector_with_transport(handler)
    data = await collector._get("posts/search", {"subreddit": "SaaS"})
    assert calls["n"] == 2
    assert data[0]["id"] == "a"


async def test_get_retries_422_query_timeout():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(422, json={"data": None, "error": "Timeout. Maybe slow down a bit"})
        return httpx.Response(200, json={"data": [_post("a", 100)]})

    collector = _collector_with_transport(handler)
    data = await collector._get("posts/search", {"subreddit": "SaaS"})
    assert calls["n"] == 2
    assert data[0]["id"] == "a"


async def test_get_does_not_retry_other_client_errors():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(400, json={"error": "Invalid parameter"})

    collector = _collector_with_transport(handler)
    with pytest.raises(ArcticShiftError):
        await collector._get("posts/search", {"subreddit": "SaaS"})
    assert calls["n"] == 1


async def test_get_raises_after_retries_run_out():
    def handler(request):
        return httpx.Response(503)

    collector = _collector_with_transport(handler)
    with pytest.raises(ArcticShiftError):
        await collector._get("posts/search", {"subreddit": "SaaS"})


async def test_subreddit_info_handles_missing_community_icon():
    def handler(request):
        return httpx.Response(200, json={"data": [{
            "display_name": "SaaS",
            "subscribers": 851575,
            "public_description": "SaaS owners",
            "community_icon": None,
            "icon_img": "https://example.com/icon.jpg?width=64",
        }]})

    collector = _collector_with_transport(handler)
    info = await collector.get_subreddit_info("saas")
    assert info["display_name"] == "r/SaaS"
    assert info["subscribers"] == 851575
    assert info["icon_url"] == "https://example.com/icon.jpg"


async def test_reddit_collector_reads_comments_from_arctic_tree(monkeypatch):
    tree = [
        {"kind": "t1", "data": {
            "id": "c1", "parent_id": "t3_p1", "body": "Top comment", "author": "alice",
            "score": 12, "created_utc": 100,
            "replies": {"kind": "Listing", "data": {"children": [
                {"kind": "t1", "data": {
                    "id": "c2", "parent_id": "t1_c1", "body": "A reply", "author": "bob",
                    "score": 4, "created_utc": 101, "replies": "",
                }},
                {"kind": "more", "data": {"count": 3, "children": ["x"]}},
            ]}},
        }},
        {"kind": "t1", "data": {
            "id": "c3", "parent_id": "t3_p1", "body": "[deleted]", "author": "[deleted]",
            "score": 1, "created_utc": 102, "replies": "",
        }},
    ]
    reddit = RedditCollector()

    async def fake_tree(post_id, limit=100):
        return tree

    async def fail_request(*args, **kwargs):
        raise AssertionError("Reddit JSON should not be called when Arctic Shift answers")

    monkeypatch.setattr(reddit.arctic, "fetch_comment_tree", fake_tree)
    monkeypatch.setattr(reddit, "_request", fail_request)

    comments = await reddit.collect_comments("p1", "SaaS", limit=50, max_depth=5)
    assert [(c.id, c.depth, c.parent_id) for c in comments] == [("c1", 0, "p1"), ("c2", 1, "c1")]


async def test_reddit_collector_tries_arctic_before_reddit_for_posts(monkeypatch):
    reddit = RedditCollector()
    order = []

    async def arctic_posts(*args, **kwargs):
        order.append("arctic")
        return []

    async def json_posts(*args, **kwargs):
        order.append("json")
        return []

    async def rss_posts(*args, **kwargs):
        order.append("rss")
        return []

    monkeypatch.setattr(reddit.arctic, "collect_posts", arctic_posts)
    monkeypatch.setattr(reddit, "_collect_posts_json", json_posts)
    monkeypatch.setattr(reddit, "_collect_posts_rss", rss_posts)

    await reddit.collect_posts("SaaS")
    assert order == ["arctic", "json", "rss"]


async def test_backfill_stores_window_and_comments_for_busiest_threads(db_engine, monkeypatch):
    from sqlalchemy import func, select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.config import Config
    from app.models import Comment, MonitoredSubreddit, Post
    from app.services import collector as collector_module
    from app.services.collector import CollectorService

    session_maker = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(collector_module, "async_session_maker", session_maker)

    now = int(datetime.now(timezone.utc).timestamp())
    service = CollectorService(Config())
    arctic = service.reddit.arctic

    raw = [
        _post("old", now - 40 * 86400, num_comments=2),
        _post("quiet", now - 100, num_comments=0),
        _post("busy", now - 90, num_comments=40),
        _post("mid", now - 80, num_comments=5),
    ]

    async def window(name, after, before=None, max_posts=None):
        lo, hi = after.timestamp(), (before or datetime.now(timezone.utc)).timestamp()
        return [arctic._parse_post(r, name) for r in raw if lo < r["created_utc"] <= hi]

    async def info(name):
        return {"display_name": "r/SaaS", "subscribers": 10, "description": "", "icon_url": None}

    fetched = []

    async def comments(post_id, subreddit_name, **kwargs):
        fetched.append(post_id)
        from app.models import Comment as C
        return [C(id=f"{post_id}-c", post_id=post_id, parent_id=post_id, body="hi",
                  author="a", score=1, depth=0, created_utc=datetime.now(timezone.utc))]

    monkeypatch.setattr(arctic, "collect_posts_window", window)
    monkeypatch.setattr(service.reddit, "get_subreddit_info", info)
    monkeypatch.setattr(service.reddit, "collect_comments", comments)

    stats = await service.backfill_subreddit("r/SaaS", days=90, comment_posts=1)

    assert stats["posts_new"] == 4
    assert stats["failed_slices"] == []
    assert fetched == ["busy"]  # only the most-discussed thread, within the budget
    async with session_maker() as session:
        assert (await session.execute(select(func.count(Post.id)))).scalar() == 4
        assert (await session.execute(select(func.count(Comment.id)))).scalar() == 1
        sub = await session.get(MonitoredSubreddit, "saas")
        assert sub is not None and sub.last_collected is not None

    # Second run refreshes posts and moves on to the next thread without comments.
    stats = await service.backfill_subreddit("saas", days=90, comment_posts=1)
    assert stats["posts_new"] == 0
    assert fetched == ["busy", "mid"]


async def test_backfill_keeps_good_slices_when_one_fails(db_engine, monkeypatch):
    from sqlalchemy import func, select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.config import Config
    from app.models import Post
    from app.services import collector as collector_module
    from app.services.collector import CollectorService

    session_maker = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(collector_module, "async_session_maker", session_maker)

    service = CollectorService(Config())
    arctic = service.reddit.arctic
    calls = {"n": 0}

    async def window(name, after, before=None, max_posts=None):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ArcticShiftError("posts/search failed after 6 attempts: HTTP 422 query timeout")
        ts = int(after.timestamp()) + 60
        return [arctic._parse_post(_post(f"p{calls['n']}", ts, num_comments=0), name)]

    async def info(name):
        return None

    monkeypatch.setattr(arctic, "collect_posts_window", window)
    monkeypatch.setattr(service.reddit, "get_subreddit_info", info)

    stats = await service.backfill_subreddit("saas", days=21, comment_posts=0)

    assert calls["n"] == 3  # three 7-day slices
    assert stats["posts_new"] == 2
    assert len(stats["failed_slices"]) == 1
    async with session_maker() as session:
        assert (await session.execute(select(func.count(Post.id)))).scalar() == 2
