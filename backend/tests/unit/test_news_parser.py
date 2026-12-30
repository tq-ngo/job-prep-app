from datetime import timedelta
from email.utils import format_datetime

import pytest

from app.core.datetime_utils import utc_now, utc_today_start
from app.scraping.news_parser import (
    _build_rss_fallback_html,
    _looks_like_google_news_shell,
    extract_article_metadata,
    parse_google_news_rss,
)


@pytest.mark.unit
def test_parse_google_news_rss_filters_by_day_noise_and_duplicates():
    now = utc_now()
    yesterday = now - timedelta(days=2)
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <item>
          <title>Today AI Chip Breakthrough - TechPub</title>
          <link>https://news.google.com/rss/articles/today-1</link>
          <pubDate>{format_datetime(now)}</pubDate>
          <source url="https://techpub.example">TechPub</source>
          <description>&lt;p&gt;Major datacenter expansion announced.&lt;/p&gt;</description>
        </item>
        <item>
          <title>Duplicate Link Story</title>
          <link>https://news.google.com/rss/articles/today-1</link>
          <pubDate>{format_datetime(now)}</pubDate>
        </item>
        <item>
          <title>Wordle today: The answer and hints - PuzzleSite</title>
          <link>https://news.google.com/rss/articles/noise-1</link>
          <pubDate>{format_datetime(now)}</pubDate>
        </item>
        <item>
          <title>Old Yesterday Story - OldPub</title>
          <link>https://news.google.com/rss/articles/old-1</link>
          <pubDate>{format_datetime(yesterday)}</pubDate>
        </item>
      </channel>
    </rss>
    """
    items = parse_google_news_rss(xml, today_start=utc_today_start(), limit=10)
    assert len(items) == 1
    assert items[0]["title"] == "Today AI Chip Breakthrough - TechPub"
    assert items[0]["source_name"] == "TechPub"
    assert items[0]["snippet"] == "Major datacenter expansion announced."


@pytest.mark.unit
def test_looks_like_google_news_shell_detects_interstitials():
    assert _looks_like_google_news_shell(
        "<html><head><title>Google News</title></head><body></body></html>",
        "https://news.google.com/rss/articles/abc",
    )
    assert _looks_like_google_news_shell(
        "<html><body>Please enable JavaScript to continue</body></html>",
        "https://example.com/story",
    )
    assert not _looks_like_google_news_shell(
        "<html><body><article><h1>Real Story</h1><p>Content</p></article></body></html>",
        "https://example.com/story",
    )


@pytest.mark.unit
def test_build_rss_fallback_html_roundtrips_through_extract_article_metadata():
    item = {
        "title": "New Compiler Release <2.0>",
        "source_name": "Systems Daily",
        "snippet": "A major compiler optimization cuts build times by 40% across large repos.",
        "published_at": "2026-12-30T10:00:00+00:00",
    }
    html = _build_rss_fallback_html(item)
    meta = extract_article_metadata("https://systems.example/compiler-2", html)

    assert meta["title"] == "New Compiler Release <2.0>"
    assert meta["author"] == "Systems Daily"
    assert "40%" in meta["content_clean"]
    assert meta["published_at"] is not None
