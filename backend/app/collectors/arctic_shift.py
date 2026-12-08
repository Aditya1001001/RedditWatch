"""Arctic Shift collector: RedditWatch's primary data source.

Reddit closed logged-out JSON (May 2026) and RSS (Nov 2026), and closes its
public API in March 2027. Arctic Shift (arctic-shift.photon-reddit.com) is a
volunteer-run Reddit archive with a free API and no key. It is the only
collection route RedditWatch can still rely on, so it comes first for posts,
comments and subreddit info.

The archive suits historical windows: a 90-day backfill per subreddit, refreshed
weekly. Scores settle about 36 hours after posting, and comments on very new
posts may not be archived yet.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

from app.models import Post

logger = logging.getLogger(__name__)

BASE_URL = "https://arctic-shift.photon-reddit.com/api"

# Seconds to wait between requests. Arctic Shift answers "Timeout. Maybe slow
# down a bit" when pushed, so stay polite by default.
DEFAULT_REQUEST_DELAY = 1.0
MAX_RETRIES = 6
MAX_BACKOFF = 60.0
PAGE_SIZE = 100


class ArcticShiftError(Exception):
    """Arctic Shift could not answer after retries."""


def _is_query_timeout(response: httpx.Response) -> bool:
    """True when Arctic Shift reports its own query timeout in the body."""
    try:
        error = response.json().get("error") or ""
    except ValueError:
        return False
    return "timeout" in str(error).lower()


class ArcticShiftCollector:
    """Collects posts, comments and subreddit info from the Arctic Shift API."""

    def __init__(self, request_delay: float = DEFAULT_REQUEST_DELAY):
        self._client: Optional[httpx.AsyncClient] = None
        self.request_delay = request_delay
        self._last_request_at: float = 0.0

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=60.0,
                follow_redirects=True,
                headers={"User-Agent": "RedditWatch/arctic-shift-collector"},
            )
        return self._client

    async def close(self):
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def _pace(self) -> None:
        """Keep at least `request_delay` seconds between requests."""
        if self.request_delay <= 0:
            return
        loop = asyncio.get_running_loop()
        wait = self._last_request_at + self.request_delay - loop.time()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_request_at = loop.time()

    async def _get(self, path: str, params: dict) -> list:
        """GET an endpoint and return its `data` list, retrying with backoff.

        Retries on network errors, 429/5xx, and Arctic Shift's in-body
        "Timeout" errors. Raises ArcticShiftError when retries run out.
        """
        client = await self._get_client()
        last_error = ""
        for attempt in range(MAX_RETRIES):
            await self._pace()
            try:
                response = await client.get(f"{BASE_URL}/{path}", params=params)
            except httpx.HTTPError as e:
                last_error = f"{type(e).__name__}: {e}"
            else:
                if response.status_code == 200:
                    body = response.json()
                    if body.get("error"):
                        last_error = str(body["error"])
                    else:
                        return body.get("data") or []
                elif response.status_code in (429, 500, 502, 503, 504):
                    last_error = f"HTTP {response.status_code}"
                    reset = response.headers.get("x-ratelimit-reset")
                    if response.status_code == 429 and reset and reset.isdigit():
                        await asyncio.sleep(min(int(reset), 60))
                elif _is_query_timeout(response):
                    # A cold query that runs too long comes back as 422 with
                    # {"error": "Timeout. Maybe slow down a bit"}; it usually
                    # succeeds on retry once the archive has warmed up.
                    last_error = f"HTTP {response.status_code} query timeout"
                else:
                    raise ArcticShiftError(
                        f"{path} HTTP {response.status_code}: {response.text[:200]}"
                    )

            backoff = min(2 ** attempt * max(self.request_delay, 2.0), MAX_BACKOFF)
            logger.warning(
                f"Arctic Shift {path} attempt {attempt + 1} failed ({last_error}); "
                f"retrying in {backoff:.1f}s"
            )
            await asyncio.sleep(backoff)

        raise ArcticShiftError(f"{path} failed after {MAX_RETRIES} attempts: {last_error}")

    def _parse_post(self, post_data: dict, subreddit_name: str) -> Optional[Post]:
        """Parse an Arctic Shift post into a Post model. Same fields as Reddit JSON."""
        if post_data.get("stickied", False):
            return None

        post_id = post_data.get("id", "")
        if not post_id:
            return None

        if post_data.get("removed_by_category"):
            return None

        return Post(
            id=post_id,
            subreddit=subreddit_name.lower(),
            title=post_data.get("title", ""),
            body=post_data.get("selftext") if post_data.get("is_self") else None,
            author=post_data.get("author", "[deleted]"),
            score=post_data.get("score", 0),
            upvote_ratio=post_data.get("upvote_ratio"),
            num_comments=post_data.get("num_comments", 0),
            permalink=post_data.get("permalink", ""),
            url=post_data.get("url") if not post_data.get("is_self") else None,
            link_flair_text=post_data.get("link_flair_text"),
            created_utc=datetime.fromtimestamp(
                post_data.get("created_utc", 0), tz=timezone.utc
            ),
        )

    async def collect_posts_window(
        self,
        subreddit_name: str,
        after: datetime,
        before: Optional[datetime] = None,
        max_posts: Optional[int] = None,
    ) -> list[Post]:
        """Collect every post in a subreddit between `after` and `before`.

        Pages oldest-first on created_utc, using the last post's timestamp as
        the next cursor, so a window of any size comes back complete. Posts
        sharing a timestamp across a page boundary are deduplicated by ID.
        Raises ArcticShiftError if a page fails after retries.
        """
        params: dict = {
            "subreddit": subreddit_name,
            "limit": PAGE_SIZE,
            "sort": "asc",
            "after": int(after.timestamp()),
        }
        if before is not None:
            params["before"] = int(before.timestamp())

        posts: list[Post] = []
        seen_ids: set[str] = set()
        pages = 0

        while True:
            items = await self._get("posts/search", params)
            pages += 1
            if not items:
                break

            new_count = 0
            for item in items:
                item_id = item.get("id")
                if not item_id or item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                new_count += 1
                post = self._parse_post(item, subreddit_name)
                if post:
                    posts.append(post)

            if max_posts is not None and len(posts) >= max_posts:
                posts = posts[:max_posts]
                break
            if new_count == 0 or len(items) < PAGE_SIZE:
                break

            last_ts = int(items[-1].get("created_utc", 0))
            # Same-second posts can straddle pages; step back one second and
            # let the seen-ID set drop the repeats.
            next_after = last_ts - 1
            if next_after < params["after"]:
                next_after = last_ts
            params["after"] = next_after

            if pages % 20 == 0:
                logger.info(
                    f"Arctic Shift r/{subreddit_name}: {len(posts)} posts so far "
                    f"(up to {datetime.fromtimestamp(last_ts, tz=timezone.utc):%Y-%m-%d})"
                )

        logger.info(
            f"Arctic Shift window r/{subreddit_name}: {len(posts)} posts in {pages} pages"
        )
        return posts

    async def collect_posts(
        self,
        subreddit_name: str,
        limit: int = 100,
        sort: str = "hot",
        time_filter: Optional[str] = None,
    ) -> list[Post]:
        """Collect one page of posts, mapping Reddit sort modes onto the archive.

        "new" is newest first; "top" is by score inside the time filter; "hot"
        and "rising" are by score within the last week.
        """
        params: dict = {
            "subreddit": subreddit_name,
            "limit": min(limit, PAGE_SIZE),
            "sort": "desc",
        }
        now = datetime.now(timezone.utc)
        if sort == "new":
            params["sort_type"] = "created_utc"
        else:
            params["sort_type"] = "score"
            windows = {"hour": 1 / 24, "day": 1, "week": 7, "month": 30, "year": 365}
            days = windows.get(time_filter or "week", 7) if sort == "top" else 7
            params["after"] = int((now - timedelta(days=days)).timestamp())

        try:
            items = await self._get("posts/search", params)
        except ArcticShiftError as e:
            logger.error(f"Arctic Shift collection failed for r/{subreddit_name}: {e}")
            return []

        posts = [p for p in (self._parse_post(i, subreddit_name) for i in items) if p]
        logger.info(f"Arctic Shift: {len(posts)} posts from r/{subreddit_name} ({sort})")
        return posts

    async def collect_posts_deep(
        self,
        subreddit_name: str,
        limit: Optional[int] = None,
        since_days: int = 30,
    ) -> list[Post]:
        """Collect all posts from the last `since_days` days (capped at `limit`)."""
        after = datetime.now(timezone.utc) - timedelta(days=since_days)
        try:
            return await self.collect_posts_window(subreddit_name, after, max_posts=limit)
        except ArcticShiftError as e:
            logger.error(f"Arctic Shift deep collection failed for r/{subreddit_name}: {e}")
            return []

    async def fetch_comment_tree(self, post_id: str, limit: int = 100) -> list[dict]:
        """Fetch a post's comment tree in Reddit's listing shape.

        Returns top-level children (`{"kind": "t1", "data": {...}}`) with
        nested `replies` listings, as Reddit's own comments endpoint does.
        """
        return await self._get("comments/tree", {"link_id": post_id, "limit": limit})

    async def get_subreddit_info(self, subreddit_name: str) -> Optional[dict]:
        """Look up subreddit metadata (subscribers, description, icon)."""
        try:
            items = await self._get("subreddits/search", {"subreddit": subreddit_name})
        except ArcticShiftError as e:
            logger.warning(f"Arctic Shift subreddit info failed for r/{subreddit_name}: {e}")
            return None

        match = next(
            (i for i in items if (i.get("display_name") or "").lower() == subreddit_name.lower()),
            items[0] if items else None,
        )
        if not match:
            return None

        name = match.get("display_name") or subreddit_name
        icon_url = (match.get("community_icon") or "").split("?")[0] or (
            match.get("icon_img") or ""
        ).split("?")[0] or None
        created = match.get("created_utc")
        return {
            "name": name,
            "display_name": f"r/{name}",
            "description": (match.get("public_description") or "")[:500],
            "subscribers": match.get("subscribers") or 0,
            "icon_url": icon_url,
            "created_utc": datetime.fromtimestamp(created, tz=timezone.utc) if created else None,
        }
