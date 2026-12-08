"""Collection orchestration service."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import json

import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy import func as sa_func

from app.collectors.reddit import RedditCollector
from app.config import Config, get_config
from app.database import async_session_maker
from app.models import Comment, MonitoredSubreddit, Post, SubscriberSnapshot
from app.models.audience import Audience, audience_subreddits
from app.services.analyzer import assess_post_signal
from app.services.rate_limiter import get_rate_limiter

logger = logging.getLogger(__name__)


class CollectorService:
    """Orchestrates Reddit data collection."""

    def __init__(self, config: Optional[Config] = None):
        self.config = config or get_config()
        # Initialise the global rate limiter with configured RPM
        get_rate_limiter(rpm=self.config.collection.rate_limit_rpm)
        self.reddit = RedditCollector(
            rate_limit_rpm=self.config.collection.rate_limit_rpm,
            arctic_request_delay=self.config.collection.arctic_shift_request_delay,
        )
        self._catalog: Optional[dict] = None
        self._directory: Optional[list[dict]] = None
        # 24-hour in-memory cache for subreddit info {name: (fetched_at, info_dict)}
        self._subreddit_info_cache: dict[str, tuple[datetime, dict]] = {}

    async def close(self):
        """Clean up resources."""
        await self.reddit.close()

    def load_subreddit_catalog(self) -> dict:
        """Load the curated subreddit catalog."""
        if self._catalog is not None:
            return self._catalog

        catalog_path = Path(__file__).parent.parent / "data" / "subreddits.yaml"
        if catalog_path.exists():
            with open(catalog_path) as f:
                self._catalog = yaml.safe_load(f) or {}
        else:
            self._catalog = {}

        return self._catalog

    def get_catalog_flat(self) -> list[dict]:
        """Get flattened catalog with category info."""
        catalog = self.load_subreddit_catalog()
        result = []

        for category, data in catalog.items():
            meta = data.get("_meta", {})
            display_name = meta.get("display_name", category.replace("_", " ").title())
            subreddits = data.get("subreddits", [])
            for sub in subreddits:
                result.append({
                    **sub,
                    "category": category,
                    "category_display_name": display_name,
                })

        return result

    def _load_directory(self) -> list[dict]:
        """Load the expanded subreddit directory (from enriched community scrape)."""
        if self._directory is not None:
            return self._directory

        directory_path = Path(__file__).parent.parent / "data" / "subreddits_directory.json"
        if directory_path.exists():
            with open(directory_path) as f:
                self._directory = json.load(f)
        else:
            self._directory = []

        return self._directory

    def get_catalog_categories(self) -> list[dict]:
        """Get list of categories with display names and counts."""
        catalog = self.load_subreddit_catalog()
        categories = []

        for category, data in catalog.items():
            meta = data.get("_meta", {})
            display_name = meta.get("display_name", category.replace("_", " ").title())
            count = len(data.get("subreddits", []))
            categories.append({
                "key": category,
                "display_name": display_name,
                "count": count,
            })

        return categories

    async def search_subreddits(
        self,
        query: str,
        limit: int = 20,
        monitored_names: Optional[set] = None,
    ) -> list[dict]:
        """Search subreddits across local catalog and Reddit's API.

        Returns merged, deduplicated results with source and monitored status.
        """
        if monitored_names is None:
            monitored_names = set()
        query_lower = query.lower()

        # 1. Catalog search (instant)
        catalog_results = []
        for entry in self.get_catalog_flat():
            name_lower = entry["name"].lower()
            desc_lower = (entry.get("description") or "").lower()
            best_for_lower = (entry.get("best_for") or "").lower()
            if (
                query_lower in name_lower
                or query_lower in desc_lower
                or query_lower in best_for_lower
            ):
                catalog_results.append({
                    "name": entry["name"],
                    "display_name": entry.get("display_name", f"r/{entry['name']}"),
                    "description": entry.get("description", ""),
                    "subscribers": entry.get("subscribers"),
                    "icon_url": entry.get("icon_url"),
                    "source": "catalog",
                    "category": entry.get("category"),
                    "is_monitored": entry["name"].lower() in monitored_names,
                })

        # 2. Directory search (local, ~6K subs)
        directory_results = []
        for entry in self._load_directory():
            name_lower = entry["name"].lower()
            desc_lower = (entry.get("description") or "").lower()
            if query_lower in name_lower or query_lower in desc_lower:
                directory_results.append({
                    "name": entry["name"],
                    "display_name": f"r/{entry['name']}",
                    "description": entry.get("description", ""),
                    "subscribers": entry.get("subscribers"),
                    "icon_url": entry.get("icon_url"),
                    "source": "directory",
                    "category": None,
                    "is_monitored": entry["name"].lower() in monitored_names,
                })

        # 3. Reddit search (network)
        reddit_results = await self.reddit.search_subreddits(query, limit)
        for r in reddit_results:
            r["source"] = "reddit"
            r["category"] = None
            r["is_monitored"] = r["name"].lower() in monitored_names

        # 4. Merge: catalog first, then directory, then reddit, deduplicate
        seen = set()
        merged = []
        for item in catalog_results + directory_results + reddit_results:
            key = item["name"].lower()
            if key not in seen:
                seen.add(key)
                merged.append(item)
            if len(merged) >= limit:
                break

        return merged

    async def test_reddit_connection(self) -> dict:
        """Test Reddit API connection."""
        return await self.reddit.test_connection()

    async def add_subreddit(
        self,
        session: AsyncSession,
        name: str,
        category: Optional[str] = None,
    ) -> MonitoredSubreddit:
        """
        Add a subreddit to monitor.

        Fetches subreddit info from Reddit and creates DB record.
        """
        # Normalize name (remove r/ prefix if present)
        name = name.lower().replace("r/", "").strip()

        # Check if already exists
        existing = await session.get(MonitoredSubreddit, name)
        if existing:
            logger.info(f"Subreddit r/{name} already being monitored")
            return existing

        # Get info from Reddit
        info = await self.reddit.get_subreddit_info(name)
        if not info:
            raise ValueError(f"Subreddit r/{name} not found or not accessible")

        # Create record
        subreddit = MonitoredSubreddit(
            name=name,
            display_name=info["display_name"],
            description=info["description"],
            subscribers=info["subscribers"],
            icon_url=info.get("icon_url"),
            category=category,
            enabled=True,
        )

        session.add(subreddit)
        await session.flush()

        logger.info(f"Added subreddit r/{name} to monitoring")
        return subreddit

    async def remove_subreddit(
        self,
        session: AsyncSession,
        name: str,
    ) -> bool:
        """Remove a subreddit from monitoring."""
        name = name.lower().replace("r/", "").strip()

        subreddit = await session.get(MonitoredSubreddit, name)
        if subreddit:
            await session.delete(subreddit)
            logger.info(f"Removed subreddit r/{name} from monitoring")
            return True

        return False

    async def toggle_subreddit(
        self,
        session: AsyncSession,
        name: str,
        enabled: bool,
    ) -> Optional[MonitoredSubreddit]:
        """Enable or disable a subreddit."""
        name = name.lower().replace("r/", "").strip()

        subreddit = await session.get(MonitoredSubreddit, name)
        if subreddit:
            subreddit.enabled = enabled
            await session.flush()
            logger.info(f"{'Enabled' if enabled else 'Disabled'} subreddit r/{name}")

        return subreddit

    async def get_monitored_subreddits(
        self,
        session: AsyncSession,
        enabled_only: bool = False,
    ) -> list[MonitoredSubreddit]:
        """Get all monitored subreddits."""
        query = select(MonitoredSubreddit)
        if enabled_only:
            query = query.where(MonitoredSubreddit.enabled == True)
        query = query.order_by(MonitoredSubreddit.name)

        result = await session.execute(query)
        return list(result.scalars().all())

    async def _save_posts_to_db(
        self,
        session: AsyncSession,
        subreddit_name: str,
        posts: list[Post],
        include_comments: bool = True,
    ) -> dict:
        """
        Save a list of posts to the database, deduplicating and optionally
        fetching comments for the top N new posts by score (budget-based).

        Returns collection statistics.
        """
        stats = {
            "subreddit": subreddit_name,
            "posts_collected": 0,
            "posts_new": 0,
            "comments_collected": 0,
        }

        comment_min_score = self.config.collection.comment_min_score
        comment_budget = self.config.collection.comments_per_collection

        # First pass: save / update all posts, collect new ones
        new_posts: list[Post] = []
        for post in posts:
            signal_score, _skip_reason = assess_post_signal(post)
            post.signal_score = signal_score
            existing = await session.get(Post, post.id)
            if existing:
                existing.score = post.score
                existing.num_comments = post.num_comments
                existing.upvote_ratio = post.upvote_ratio
                existing.signal_score = signal_score
                stats["posts_collected"] += 1
            else:
                session.add(post)
                stats["posts_collected"] += 1
                stats["posts_new"] += 1
                if post.score >= comment_min_score:
                    new_posts.append(post)

        # Second pass: fetch comments only for top N new posts by score
        if include_comments and self.config.collection.include_comments and new_posts:
            # Sort by score descending, take top N
            new_posts.sort(key=lambda p: p.score, reverse=True)
            for post in new_posts[:comment_budget]:
                comments = await self.reddit.collect_comments(
                    post.id,
                    subreddit_name,
                    limit=self.config.collection.max_comments_per_post,
                    max_depth=self.config.collection.max_comment_depth,
                    include_nested=True,
                )
                for comment in comments:
                    existing_comment = await session.get(Comment, comment.id)
                    if not existing_comment:
                        session.add(comment)
                        stats["comments_collected"] += 1

        # Update subreddit metadata
        subreddit = await session.get(MonitoredSubreddit, subreddit_name)
        if subreddit:
            subreddit.last_collected = datetime.now(timezone.utc)
            subreddit.post_count += stats["posts_new"]

        await session.flush()
        return stats

    async def _get_subreddit_info_cached(self, subreddit_name: str) -> Optional[dict]:
        """Return subreddit info, using a 24-hour in-memory cache."""
        cached = self._subreddit_info_cache.get(subreddit_name)
        if cached:
            fetched_at, info = cached
            if datetime.now(timezone.utc) - fetched_at < timedelta(hours=24):
                logger.debug(f"Subreddit info cache hit for r/{subreddit_name}")
                return info

        info = await self.reddit.get_subreddit_info(subreddit_name)
        if info:
            self._subreddit_info_cache[subreddit_name] = (
                datetime.now(timezone.utc),
                info,
            )
        return info

    async def _record_subscriber_snapshot(
        self,
        session: AsyncSession,
        subreddit_name: str,
    ) -> None:
        """Record a subscriber count snapshot for growth tracking.

        Uses a 24-hour cache so we only hit Reddit once per sub per day.
        """
        try:
            info = await self._get_subreddit_info_cached(subreddit_name)
            if not info or not info.get("subscribers"):
                return

            count = info["subscribers"]

            # Update MonitoredSubreddit with latest count + icon
            subreddit = await session.get(MonitoredSubreddit, subreddit_name)
            if subreddit:
                subreddit.subscribers = count
                if not subreddit.icon_url and info.get("icon_url"):
                    subreddit.icon_url = info["icon_url"]

            # Check if we already have a snapshot with this count today
            today_start = datetime.now(timezone.utc).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            existing = await session.execute(
                select(SubscriberSnapshot)
                .where(SubscriberSnapshot.subreddit_name == subreddit_name)
                .where(SubscriberSnapshot.recorded_at >= today_start)
                .where(SubscriberSnapshot.subscriber_count == count)
            )
            if existing.scalar_one_or_none():
                return

            snapshot = SubscriberSnapshot(
                subreddit_name=subreddit_name,
                subscriber_count=count,
            )
            session.add(snapshot)
            await session.flush()
            logger.debug(f"Recorded subscriber snapshot for r/{subreddit_name}: {count}")
        except Exception as e:
            logger.warning(f"Failed to record subscriber snapshot for r/{subreddit_name}: {e}")

    async def get_staleness(self, threshold_hours: float) -> dict:
        """Check how stale the collection data is.

        Returns {stale: bool, oldest_collection_hours: float | None,
                 subreddits_never_collected: int, total_subreddits: int}
        """
        async with async_session_maker() as session:
            subreddits = await self.get_monitored_subreddits(session, enabled_only=True)

        if not subreddits:
            return {
                "stale": False,
                "oldest_collection_hours": None,
                "subreddits_never_collected": 0,
                "total_subreddits": 0,
            }

        never_collected = sum(1 for s in subreddits if s.last_collected is None)
        collected_times = [
            s.last_collected for s in subreddits if s.last_collected is not None
        ]

        if not collected_times:
            # All subs are never-collected
            return {
                "stale": True,
                "oldest_collection_hours": None,
                "subreddits_never_collected": never_collected,
                "total_subreddits": len(subreddits),
            }

        oldest = min(collected_times)
        # Ensure timezone-aware comparison
        now = datetime.now(timezone.utc)
        if oldest.tzinfo is None:
            oldest = oldest.replace(tzinfo=timezone.utc)
        hours_ago = (now - oldest).total_seconds() / 3600

        return {
            "stale": hours_ago > threshold_hours or never_collected > 0,
            "oldest_collection_hours": round(hours_ago, 1),
            "subreddits_never_collected": never_collected,
            "total_subreddits": len(subreddits),
        }

    async def collect_subreddit(
        self,
        session: AsyncSession,
        subreddit_name: str,
        include_comments: bool = True,
    ) -> dict:
        """
        Collect posts (and optionally comments) from a subreddit.

        Fetches from each configured sort mode (default: hot + new) and
        deduplicates by post ID before saving.

        Returns collection statistics.
        """
        sort_modes = self.config.collection.regular_sort_modes
        seen_ids: set[str] = set()
        posts: list = []

        for sort_mode in sort_modes:
            batch = await self.reddit.collect_posts(
                subreddit_name,
                limit=self.config.collection.posts_per_subreddit,
                sort=sort_mode,
            )
            for post in batch:
                if post.id not in seen_ids:
                    seen_ids.add(post.id)
                    posts.append(post)

        if not posts:
            logger.warning(f"No posts returned for r/{subreddit_name} - possible rate limit")
            return {
                "subreddit": subreddit_name,
                "posts_collected": 0,
                "posts_new": 0,
                "comments_collected": 0,
            }

        stats = await self._save_posts_to_db(
            session, subreddit_name, posts, include_comments
        )

        # Record subscriber count snapshot for growth tracking
        await self._record_subscriber_snapshot(session, subreddit_name)

        logger.info(
            f"Collected from r/{subreddit_name}: "
            f"{stats['posts_new']} new posts, {stats['comments_collected']} comments"
        )
        return stats

    async def collect_subreddit_deep(
        self,
        session: AsyncSession,
        subreddit_name: str,
        include_comments: bool = True,
        since_date: Optional[datetime] = None,
    ) -> dict:
        """
        Deep collect from a subreddit using multiple sort/time combos with pagination.

        Returns collection statistics.
        """
        posts = await self.reddit.collect_posts_deep(
            subreddit_name,
            sort_configs=self.config.collection.sort_modes,
            max_pages=self.config.collection.max_pages_per_sort,
            rate_limit_delay=self.config.collection.rate_limit_delay,
            modes_per_run=self.config.collection.deep_sort_modes_per_run,
            since_date=since_date,
        )

        if not posts:
            logger.warning(f"No posts returned for deep collect r/{subreddit_name}")
            return {
                "subreddit": subreddit_name,
                "posts_collected": 0,
                "posts_new": 0,
                "comments_collected": 0,
            }

        stats = await self._save_posts_to_db(
            session, subreddit_name, posts, include_comments
        )

        # Record subscriber count snapshot for growth tracking
        await self._record_subscriber_snapshot(session, subreddit_name)

        logger.info(
            f"Deep collected from r/{subreddit_name}: "
            f"{stats['posts_new']} new posts, {stats['comments_collected']} comments"
        )
        return stats

    async def collect_all(
        self, deep: bool = False, since_date: Optional[datetime] = None,
    ) -> dict:
        """
        Collect from all enabled subreddits sequentially.

        With the global rate limiter, concurrency just creates queue contention
        — requests go through at the configured RPM regardless.  Sequential
        collection is simpler and more predictable.

        Failed subreddits are retried once at the end of the run.

        Args:
            deep: If True, use multi-sort paginated collection
            since_date: If set, passed through to deep collection for date-based stopping

        Returns aggregate statistics.
        """
        total_stats = {
            "subreddits_processed": 0,
            "posts_collected": 0,
            "posts_new": 0,
            "comments_collected": 0,
            "errors": [],
            "retried": [],
        }

        async with async_session_maker() as session:
            # Only collect subreddits that belong to at least one active (followed) audience
            active_sub_names = (
                select(audience_subreddits.c.subreddit_name)
                .join(Audience, Audience.id == audience_subreddits.c.audience_id)
                .where(Audience.active == True)
                .distinct()
            )
            result = await session.execute(
                select(MonitoredSubreddit)
                .where(MonitoredSubreddit.enabled == True)
                .where(MonitoredSubreddit.name.in_(active_sub_names))
                .order_by(MonitoredSubreddit.name)
            )
            subreddits = list(result.scalars().all())

        sub_names = [sub.name for sub in subreddits]
        if not sub_names:
            total_stats["skipped_reason"] = (
                "No followed audiences with monitored subreddits. "
                "Follow an audience before running Collect All."
            )
            logger.info("Collection skipped: no followed audiences with monitored subreddits")
            return total_stats

        retry_queue: list[str] = []

        # --- First pass: sequential collection ---
        for name in sub_names:
            result = await self._collect_one(name, deep=deep, since_date=since_date)
            if result is None:
                continue
            if "error" in result:
                total_stats["errors"].append({
                    "subreddit": result["error"],
                    "error": result["message"],
                })
                retry_queue.append(name)
            else:
                self._accumulate_stats(total_stats, result)

        # --- Retry pass: one retry per failed sub ---
        if retry_queue:
            logger.info(f"Retrying {len(retry_queue)} failed subreddits: {retry_queue}")
            for name in retry_queue:
                result = await self._collect_one(name, deep=deep, since_date=since_date)
                if result is None:
                    continue
                if "error" in result:
                    logger.warning(f"Retry also failed for r/{name}: {result['message']}")
                else:
                    # Remove original error, count as success
                    total_stats["errors"] = [
                        e for e in total_stats["errors"] if e["subreddit"] != name
                    ]
                    total_stats["retried"].append(name)
                    self._accumulate_stats(total_stats, result)

        logger.info(
            f"Collection complete: {total_stats['subreddits_processed']} subreddits, "
            f"{total_stats['posts_new']} new posts"
            + (f", {len(total_stats['retried'])} retried" if total_stats["retried"] else "")
        )

        return total_stats

    async def _collect_one(
        self,
        subreddit_name: str,
        deep: bool = False,
        since_date: Optional[datetime] = None,
    ) -> Optional[dict]:
        """Collect a single subreddit inside its own session."""
        try:
            async with async_session_maker() as session:
                if deep:
                    stats = await self.collect_subreddit_deep(
                        session,
                        subreddit_name,
                        include_comments=self.config.collection.include_comments,
                        since_date=since_date,
                    )
                else:
                    stats = await self.collect_subreddit(
                        session,
                        subreddit_name,
                        include_comments=self.config.collection.include_comments,
                    )
                await session.commit()
                return stats
        except Exception as e:
            logger.error(f"Error collecting from r/{subreddit_name}: {e}")
            return {"error": subreddit_name, "message": str(e)}

    @staticmethod
    def _accumulate_stats(total: dict, result: dict) -> None:
        """Merge a single subreddit result into the running total."""
        total["subreddits_processed"] += 1
        total["posts_collected"] += result["posts_collected"]
        total["posts_new"] += result["posts_new"]
        total["comments_collected"] += result["comments_collected"]

    async def _active_subreddit_names(self, session: AsyncSession) -> list[str]:
        """Enabled subreddits that belong to at least one followed audience."""
        active_sub_names = (
            select(audience_subreddits.c.subreddit_name)
            .join(Audience, Audience.id == audience_subreddits.c.audience_id)
            .where(Audience.active == True)
            .distinct()
        )
        result = await session.execute(
            select(MonitoredSubreddit.name)
            .where(MonitoredSubreddit.enabled == True)
            .where(MonitoredSubreddit.name.in_(active_sub_names))
            .order_by(MonitoredSubreddit.name)
        )
        return list(result.scalars().all())

    async def ensure_monitored(
        self,
        session: AsyncSession,
        name: str,
        category: Optional[str] = None,
    ) -> MonitoredSubreddit:
        """Return the monitored subreddit, creating it from Arctic Shift info if new.

        Unlike add_subreddit this never fails on a missing info lookup: the
        archive may know the posts even when subreddit metadata is unavailable.
        """
        name = name.lower().removeprefix("r/").strip()
        subreddit = await session.get(MonitoredSubreddit, name)
        if subreddit:
            return subreddit

        info = await self.reddit.get_subreddit_info(name) or {}
        subreddit = MonitoredSubreddit(
            name=name,
            display_name=info.get("display_name") or f"r/{name}",
            description=info.get("description"),
            subscribers=info.get("subscribers"),
            icon_url=info.get("icon_url"),
            category=category,
            enabled=True,
        )
        session.add(subreddit)
        await session.flush()
        logger.info(f"Now monitoring r/{name}")
        return subreddit

    async def backfill_subreddit(
        self,
        subreddit_name: str,
        days: Optional[int] = None,
        comment_posts: Optional[int] = None,
    ) -> dict:
        """Pull every post from the last `days` days via Arctic Shift and store it.

        Existing posts get their scores and comment counts refreshed, so the
        same call works as the weekly refresh. Comments are fetched for the
        `comment_posts` most-discussed posts in the window that have none
        stored yet. Commits as it goes, so an interrupted run keeps its work.
        """
        cfg = self.config.collection
        days = days if days is not None else cfg.backfill_days
        comment_posts = comment_posts if comment_posts is not None else cfg.backfill_comment_posts
        name = subreddit_name.lower().removeprefix("r/").strip()
        now = datetime.now(timezone.utc)
        window_start = now - timedelta(days=days)
        slice_days = max(1, cfg.backfill_slice_days)

        stats = {
            "subreddit": name,
            "days": days,
            "posts_collected": 0,
            "posts_new": 0,
            "comments_collected": 0,
            "comment_posts_fetched": 0,
            "oldest_post": None,
            "newest_post": None,
            "failed_slices": [],
        }

        async with async_session_maker() as session:
            await self.ensure_monitored(session, name)
            await session.commit()

        # Pull the window in bounded slices. Bounded queries are cheaper for the
        # archive, and saving each slice as it lands means one failing slice
        # costs only that slice; a re-run fills it in.
        ranked: list[tuple[int, int, str]] = []  # (num_comments, score, id)
        oldest: Optional[datetime] = None
        newest: Optional[datetime] = None
        slice_start = window_start
        while slice_start < now:
            slice_end = min(slice_start + timedelta(days=slice_days), now)
            try:
                posts = await self.reddit.arctic.collect_posts_window(
                    name, slice_start, before=slice_end
                )
            except Exception as e:
                logger.error(
                    f"Backfill r/{name}: slice {slice_start:%Y-%m-%d} to "
                    f"{slice_end:%Y-%m-%d} failed: {e}"
                )
                stats["failed_slices"].append({
                    "start": slice_start.isoformat(),
                    "end": slice_end.isoformat(),
                    "error": str(e),
                })
                slice_start = slice_end
                continue

            for post in posts:
                if post.num_comments > 0:
                    ranked.append((post.num_comments, post.score, post.id))
                if post.created_utc:
                    oldest = min(oldest, post.created_utc) if oldest else post.created_utc
                    newest = max(newest, post.created_utc) if newest else post.created_utc

            async with async_session_maker() as session:
                saved = await self._save_posts_to_db(session, name, posts, include_comments=False)
                await session.commit()
            stats["posts_collected"] += saved["posts_collected"]
            stats["posts_new"] += saved["posts_new"]
            slice_start = slice_end

        stats["oldest_post"] = oldest.isoformat() if oldest else None
        stats["newest_post"] = newest.isoformat() if newest else None

        async with async_session_maker() as session:
            await self._record_subscriber_snapshot(session, name)
            await session.commit()

        if stats["posts_collected"] == 0 and stats["failed_slices"]:
            raise RuntimeError(
                f"every slice failed for r/{name}: {stats['failed_slices'][-1]['error']}"
            )

        post_ids = list(dict.fromkeys(pid for _, _, pid in sorted(ranked, reverse=True)))
        if comment_posts <= 0 or not post_ids:
            return stats

        # Comments for the most-discussed threads that don't have any stored yet.
        async with async_session_maker() as session:
            have = set(
                (
                    await session.execute(
                        select(Comment.post_id)
                        .where(Comment.post_id.in_(post_ids))
                        .distinct()
                    )
                ).scalars().all()
            )

        targets = [pid for pid in post_ids if pid not in have][:comment_posts]
        for i, post_id in enumerate(targets, start=1):
            comments = await self.reddit.collect_comments(
                post_id,
                name,
                limit=cfg.max_comments_per_post,
                max_depth=cfg.max_comment_depth,
                include_nested=True,
            )
            async with async_session_maker() as session:
                for comment in comments:
                    if not await session.get(Comment, comment.id):
                        session.add(comment)
                        stats["comments_collected"] += 1
                await session.commit()
            stats["comment_posts_fetched"] += 1
            if i % 10 == 0:
                logger.info(f"Backfill r/{name}: comments for {i}/{len(targets)} threads")

        logger.info(
            f"Backfill r/{name}: {stats['posts_collected']} posts "
            f"({stats['posts_new']} new) over {days} days, "
            f"{stats['comments_collected']} comments from {stats['comment_posts_fetched']} threads"
            + (f", {len(stats['failed_slices'])} failed slices" if stats["failed_slices"] else "")
        )
        return stats

    async def backfill_all(
        self,
        subreddits: Optional[list[str]] = None,
        days: Optional[int] = None,
        comment_posts: Optional[int] = None,
    ) -> dict:
        """Backfill the given subreddits, or every followed one if none are given.

        One subreddit failing does not stop the rest; failures are listed in
        `errors`.
        """
        if subreddits is None:
            async with async_session_maker() as session:
                subreddits = await self._active_subreddit_names(session)

        total = {
            "subreddits_processed": 0,
            "posts_collected": 0,
            "posts_new": 0,
            "comments_collected": 0,
            "per_subreddit": [],
            "errors": [],
        }
        for name in subreddits:
            try:
                result = await self.backfill_subreddit(name, days, comment_posts)
            except Exception as e:
                logger.error(f"Backfill failed for r/{name}: {e}")
                total["errors"].append({"subreddit": name, "error": str(e)})
                continue
            total["subreddits_processed"] += 1
            total["posts_collected"] += result["posts_collected"]
            total["posts_new"] += result["posts_new"]
            total["comments_collected"] += result["comments_collected"]
            total["per_subreddit"].append(result)

        logger.info(
            f"Backfill complete: {total['subreddits_processed']} subreddits, "
            f"{total['posts_new']} new posts, {total['comments_collected']} comments, "
            f"{len(total['errors'])} errors"
        )
        return total

    async def seed_collection(self) -> dict:
        """
        One-time deep scrape of all monitored subreddits.

        Uses all configured sort modes with pagination to build initial dataset.
        Returns aggregate statistics.
        """
        logger.info("Starting seed collection (deep scrape of all subreddits)...")
        return await self.collect_all(deep=True)

    async def refresh_comments(
        self,
        session: AsyncSession,
        post_id: str,
        subreddit_name: str,
    ) -> dict:
        """
        Refresh comments for an existing post.

        Re-fetches all comments including nested replies, updates existing
        comments' scores, and adds any new comments.

        Returns refresh statistics.
        """
        stats = {
            "post_id": post_id,
            "comments_updated": 0,
            "comments_new": 0,
            "comments_total": 0,
        }

        # Fetch fresh comments from Reddit
        comments = await self.reddit.collect_comments(
            post_id,
            subreddit_name,
            limit=self.config.collection.max_comments_per_post,
            max_depth=self.config.collection.max_comment_depth,
            include_nested=True,
        )

        stats["comments_total"] = len(comments)

        for comment in comments:
            existing = await session.get(Comment, comment.id)
            if existing:
                # Update score (engagement may have changed)
                if existing.score != comment.score:
                    existing.score = comment.score
                    stats["comments_updated"] += 1
            else:
                # New comment
                session.add(comment)
                stats["comments_new"] += 1

        await session.flush()

        logger.info(
            f"Refreshed comments for post {post_id}: "
            f"{stats['comments_new']} new, {stats['comments_updated']} updated"
        )

        return stats

    async def refresh_young_posts(self) -> dict:
        """
        Refresh engagement data for posts less than N days old.

        Batches posts into groups of 100, fetches fresh metadata via /by_id/,
        and updates score, num_comments, and upvote_ratio. Also refreshes
        comments for the top growing posts.

        Returns refresh statistics.
        """
        max_age_days = self.config.collection.young_post_max_age_days
        comment_limit = self.config.collection.young_post_comment_refresh_limit
        comment_min_score = self.config.collection.young_post_comment_min_score
        cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)

        total_stats = {
            "posts_checked": 0,
            "posts_updated": 0,
            "comments_new": 0,
            "comments_updated": 0,
            "errors": [],
        }

        async with async_session_maker() as session:
            # Query for young posts
            query = (
                select(Post)
                .where(Post.created_utc >= cutoff)
                .order_by(Post.created_utc.desc())
            )
            result = await session.execute(query)
            young_posts = list(result.scalars().all())

            if not young_posts:
                logger.info("No young posts to refresh")
                return total_stats

            total_stats["posts_checked"] = len(young_posts)
            post_ids = [p.id for p in young_posts]

            # Fetch fresh metadata in batches of 100
            try:
                fresh_posts = await self.reddit.fetch_posts_by_id(post_ids)
            except Exception as e:
                logger.error(f"Failed to fetch young posts by ID: {e}")
                total_stats["errors"].append({"error": str(e)})
                return total_stats

            # Build lookup for quick matching
            fresh_lookup = {p.id: p for p in fresh_posts}

            # Track score jumps for comment refresh prioritization
            score_jumps: list[tuple[Post, int]] = []  # (db_post, jump)

            for db_post in young_posts:
                fresh = fresh_lookup.get(db_post.id)
                if not fresh:
                    continue

                jump = fresh.score - db_post.score
                changed = False

                if db_post.score != fresh.score:
                    db_post.score = fresh.score
                    changed = True
                if db_post.num_comments != fresh.num_comments:
                    db_post.num_comments = fresh.num_comments
                    changed = True
                if db_post.upvote_ratio != fresh.upvote_ratio:
                    db_post.upvote_ratio = fresh.upvote_ratio
                    changed = True

                if changed:
                    total_stats["posts_updated"] += 1
                    if jump > 0 and fresh.score >= comment_min_score:
                        score_jumps.append((db_post, jump))

            # Refresh comments for top growing posts
            score_jumps.sort(key=lambda x: x[1], reverse=True)
            for db_post, jump in score_jumps[:comment_limit]:
                try:
                    stats = await self.refresh_comments(
                        session, db_post.id, db_post.subreddit
                    )
                    total_stats["comments_new"] += stats["comments_new"]
                    total_stats["comments_updated"] += stats["comments_updated"]
                except Exception as e:
                    logger.error(
                        f"Error refreshing comments for young post {db_post.id}: {e}"
                    )
                    total_stats["errors"].append({
                        "post_id": db_post.id,
                        "error": str(e),
                    })

            await session.commit()

        logger.info(
            f"Young post refresh: {total_stats['posts_checked']} checked, "
            f"{total_stats['posts_updated']} updated, "
            f"{total_stats['comments_new']} new comments"
        )

        return total_stats

    async def refresh_hot_conversations(
        self,
        min_score: int = 10,
        min_comments: int = 5,
        limit: int = 10,
    ) -> dict:
        """
        Refresh comments for high-engagement posts.

        Targets posts with high scores/comment counts that may have
        valuable new replies since initial collection.

        Args:
            min_score: Minimum post score to consider
            min_comments: Minimum comment count to consider
            limit: Maximum number of posts to refresh

        Returns:
            Aggregate refresh statistics
        """
        total_stats = {
            "posts_refreshed": 0,
            "comments_new": 0,
            "comments_updated": 0,
            "errors": [],
        }

        async with async_session_maker() as session:
            # Find high-engagement posts
            query = (
                select(Post)
                .where(Post.score >= min_score)
                .where(Post.num_comments >= min_comments)
                .order_by(Post.score.desc())
                .limit(limit)
            )
            result = await session.execute(query)
            posts = list(result.scalars().all())

            for post in posts:
                try:
                    stats = await self.refresh_comments(
                        session,
                        post.id,
                        post.subreddit,
                    )
                    total_stats["posts_refreshed"] += 1
                    total_stats["comments_new"] += stats["comments_new"]
                    total_stats["comments_updated"] += stats["comments_updated"]
                except Exception as e:
                    logger.error(f"Error refreshing comments for {post.id}: {e}")
                    total_stats["errors"].append({
                        "post_id": post.id,
                        "error": str(e),
                    })

            # Batch-update post metadata (score, num_comments, upvote_ratio)
            # for all refreshed posts — 1 API call for up to 100 posts
            if posts:
                try:
                    post_ids = [p.id for p in posts]
                    fresh_posts = await self.reddit.fetch_posts_by_id(post_ids)
                    fresh_lookup = {p.id: p for p in fresh_posts}
                    for post in posts:
                        fresh = fresh_lookup.get(post.id)
                        if fresh:
                            post.score = fresh.score
                            post.num_comments = fresh.num_comments
                            post.upvote_ratio = fresh.upvote_ratio
                except Exception as e:
                    logger.warning(f"Failed to batch-update post metadata: {e}")

            await session.commit()

        logger.info(
            f"Refreshed {total_stats['posts_refreshed']} hot conversations: "
            f"{total_stats['comments_new']} new comments"
        )

        return total_stats


# Global collector instance
_collector: Optional[CollectorService] = None


def get_collector() -> CollectorService:
    """Get the global collector service."""
    global _collector
    if _collector is None:
        _collector = CollectorService()
    return _collector


async def shutdown_collector():
    """Shutdown the global collector."""
    global _collector
    if _collector is not None:
        await _collector.close()
        _collector = None
