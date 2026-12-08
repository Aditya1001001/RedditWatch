"""Tests for derived signal pattern behavior."""

from datetime import datetime, timezone

import pytest

from app.api.analysis import (
    derive_signal_pattern,
    get_insights,
    get_insights_type_breakdown,
)
from app.models import Insight, Post


def make_insight(
    *,
    post_id: str = "p1",
    subreddit: str = "gardening",
    insight_type: str = "pain_point",
    theme_key: str = "general",
    title: str = "Frustration with Creeping Charlie",
    quote: str = "Creeping Charlie is ruining my life.",
) -> Insight:
    post = Post(
        id=post_id,
        subreddit=subreddit,
        title=f"Post {post_id}",
        score=10,
        num_comments=2,
        analyzed=True,
        analysis_status="complete",
        permalink=f"/r/{subreddit}/comments/{post_id}/post/",
        created_utc=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    return Insight(
        post_id=post_id,
        post=post,
        type=insight_type,
        theme_key=theme_key,
        title=title,
        description="Demo signal",
        quote=quote,
        quote_score=5,
        intensity_score=80,
        permalink=post.permalink,
    )


def test_derive_signal_pattern_maps_weed_pain():
    insight = make_insight()

    pattern = derive_signal_pattern(insight)

    assert pattern["pattern_key"] == "weed_invasive_control"
    assert pattern["pattern_label"] == "Weed and invasive plant control"


def test_derive_signal_pattern_maps_plant_care_advice():
    insight = make_insight(
        insight_type="advice_request",
        theme_key="lowercase_underscore_theme",
        title="Seeking plant care advice",
        quote="Can anyone tell me what these are and about how often to water them?",
    )

    pattern = derive_signal_pattern(insight)

    assert pattern["pattern_key"] == "plant_care_watering_guidance"
    assert pattern["pattern_label"] == "Plant care and watering guidance"


@pytest.mark.asyncio
async def test_type_breakdown_groups_by_derived_cross_subreddit_pattern(db_session):
    rows = [
        make_insight(post_id="p1", subreddit="gardening"),
        make_insight(
            post_id="p2",
            subreddit="lawncare",
            title="Overwhelming Creeping Charlie Infestation",
            quote="I would say a solid 80% of my yard is creeping charlie turf now.",
        ),
        make_insight(
            post_id="p3",
            subreddit="succulents",
            title="Weeding Challenges",
            quote="might be a pain to weed the bare dirt in between",
        ),
    ]
    for insight in rows:
        db_session.add(insight.post)
        db_session.add(insight)
    await db_session.flush()

    result = await get_insights_type_breakdown(
        type="pain_point",
        audience_id=None,
        subreddits=None,
        session=db_session,
    )

    topic = result["topics"][0]
    assert topic["pattern_key"] == "weed_invasive_control"
    assert topic["pattern_label"] == "Weed and invasive plant control"
    assert topic["count"] == 3
    assert topic["subreddit_count"] == 3


@pytest.mark.asyncio
async def test_get_insights_filters_by_pattern_key(db_session):
    matching = make_insight(post_id="p1", subreddit="gardening")
    other = make_insight(
        post_id="p2",
        subreddit="vegetablegardening",
        title="Loss of plants due to frost",
        quote="I just lost about 200 plants this past weekend due to a light frost.",
    )
    for insight in [matching, other]:
        db_session.add(insight.post)
        db_session.add(insight)
    await db_session.flush()

    result = await get_insights(
        type="pain_point",
        pattern_key="weed_invasive_control",
        theme_key=None,
        sort=None,
        limit=50,
        audience_id=None,
        subreddits=None,
        session=db_session,
    )

    assert len(result) == 1
    assert result[0].pattern_key == "weed_invasive_control"
    assert result[0].title == "Frustration with Creeping Charlie"
