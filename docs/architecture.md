# RedditWatch Architecture

## System Overview

```text
Browser
  Alpine.js + Tailwind + Chart.js
  audiences, discovery, market signals, search, Q&A, export
    |
FastAPI backend
  posts, subreddits, audiences, collection, analysis, search, export APIs
    |
    |-- SQLite
    |     posts, comments, audiences, signals, themes, subscriber snapshots
    |
    |-- Reddit collection
    |     Arctic Shift archive (primary, 90-day backfill), Reddit JSON/RSS fallback
    |
    |-- LLM analysis
    |     Ollama by default, optional Claude/OpenAI-compatible providers
    |
    |-- ChromaDB
          semantic signal index for search and retrieval-augmented Q&A
```

## Data Flow

1. A user creates and follows an audience made of subreddits.
2. The collector fetches posts and selected comments from followed audiences.
3. Posts are stored in SQLite and scored for research signal.
4. Deleted, thin, or low-response self-promotional posts can be marked `skipped` before LLM analysis.
5. The analyzer sends high-signal post context to the configured LLM provider.
6. Extracted market signals are stored with type, theme, quote, author, source link, and model metadata.
7. Signals are indexed in ChromaDB for semantic search.
8. The UI displays themes, source-backed signal cards, Q&A, and export options.

## Core Models

### Post

- Reddit post metadata: subreddit, title, body, author, score, comments, permalink.
- Analysis state: `analysis_status`, `analysis_error`, `analysis_skip_reason`.
- Research signal: `signal_score`.

### Comment

- Reddit comment metadata, parent relationship, author, score, body, and depth.
- Used as source evidence for signal extraction.

### Insight

- Internal model name for a market signal. Kept as `Insight` for schema/API compatibility.
- Stores type, theme, title, description, quote, quote author, product name, sentiment, and source permalink.
- Used for themes, semantic search, Q&A, and exports.

### Audience

- Named research segment made of subreddits.
- `active` controls whether the audience is followed and included in collection.

## Key Subsystems

### Collection

- `backend/app/collectors/reddit.py`
- `backend/app/collectors/arctic_shift.py`
- `backend/app/services/collector.py`

Arctic Shift is the primary source for posts, comments and subreddit info. Reddit closed logged-out JSON in May 2026 and RSS on 13 Nov 2026, and closes its public API in March 2027, so the Reddit endpoints remain only as fallbacks.

The main way data arrives is a historical backfill: every post from the last 90 days per subreddit (`collection.backfill_days`), pulled oldest-first in 7-day slices (`collection.backfill_slice_days`) that are saved as they land, plus comment trees for the most-discussed threads (`collection.backfill_comment_posts`). Re-running it refreshes scores for stored posts, so it doubles as the weekly refresh. Run it with `scripts/backfill.py` or `POST /api/collect/backfill`.

Collection is sequential and paced (`collection.arctic_shift_request_delay`), with retries and backoff when Arctic Shift asks clients to slow down. Without explicit subreddits it covers followed audiences only.

### Analysis

- `backend/app/services/analyzer.py`
- `backend/app/llm/`

Analysis is provider-agnostic. The app defaults to Ollama for local use and can use Claude or OpenAI-compatible APIs. Before calling the LLM, RedditWatch scores posts and skips obvious low-signal candidates.

### Search And Q&A

- `backend/app/services/search.py`
- `backend/app/api/search.py`
- `backend/app/api/audiences.py`

ChromaDB stores market signal embeddings. Search and audience Q&A are scoped by audience subreddits so answers stay tied to the selected research segment.

### Runtime Storage

- `data/redditwatch.db` stores app data.
- `data/chroma/` stores the vector index.
- `scripts/reset-runtime-data.sh` archives runtime state and recreates an empty DB for demos.

## Catalog Data

- `backend/app/data/subreddits.yaml`: 283 curated subreddits across 50 categories.
- `backend/app/data/subreddits_directory.json`: 6,089 subreddits with at least 100k subscribers.
- See [subreddit-data-inventory.md](subreddit-data-inventory.md) for details.

## Security And Privacy

RedditWatch is designed as a local/self-hosted app. It does not include authentication and should not be exposed directly to the public internet without access control in front of it.
