#!/usr/bin/env python3
"""Backfill subreddit history from Arctic Shift into the local database.

Pulls every post from the last N days (default 90) for each subreddit, refreshes
scores for posts already stored, and fetches comments for the most-discussed
threads. Re-run it weekly to keep the window current.

Examples:
    venv/bin/python scripts/backfill.py SaaS indiehackers SideProject
    venv/bin/python scripts/backfill.py SaaS --days 30 --comment-posts 20
    venv/bin/python scripts/backfill.py SaaS Entrepreneur --audience "Founders"
    venv/bin/python scripts/backfill.py            # every followed audience
"""

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = ROOT_DIR / "backend"
sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import select  # noqa: E402

from app.database import async_session_maker, init_db  # noqa: E402
from app.models import Audience, MonitoredSubreddit  # noqa: E402
from app.services.collector import CollectorService  # noqa: E402


async def attach_to_audience(name: str, subreddits: list[str]) -> None:
    """Create the audience if needed, follow it, and add the subreddits to it."""
    async with async_session_maker() as session:
        audience = (
            await session.execute(select(Audience).where(Audience.name == name))
        ).scalar_one_or_none()
        if audience is None:
            audience = Audience(name=name, active=True, color="#d4a373")
            session.add(audience)
            await session.flush()
            await session.refresh(audience, ["subreddits"])
        audience.active = True

        have = {s.name for s in audience.subreddits}
        for sub in subreddits:
            if sub in have:
                continue
            monitored = await session.get(MonitoredSubreddit, sub)
            if monitored:
                audience.subreddits.append(monitored)
        await session.commit()


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("subreddits", nargs="*", help="Subreddit names (default: followed audiences)")
    parser.add_argument("--days", type=int, default=None, help="Days of history (default: config, 90)")
    parser.add_argument(
        "--comment-posts", type=int, default=None,
        help="Most-discussed posts per subreddit to fetch comments for (default: config, 50)",
    )
    parser.add_argument("--audience", default=None, help="Add the subreddits to this audience and follow it")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    await init_db()
    names = [s.lower().removeprefix("r/") for s in args.subreddits] or None

    collector = CollectorService()
    try:
        result = await collector.backfill_all(names, days=args.days, comment_posts=args.comment_posts)
    finally:
        await collector.close()

    if args.audience and names:
        done = [r["subreddit"] for r in result["per_subreddit"]]
        await attach_to_audience(args.audience, done)

    print(json.dumps(result, indent=2, default=str))
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
