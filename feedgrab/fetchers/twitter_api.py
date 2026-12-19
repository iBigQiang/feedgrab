# -*- coding: utf-8 -*-
"""
Paid X API client for tweet data retrieval.

Supports:
    - Advanced Search (date-ranged, engagement-filtered)
    - User Last Tweets (chronological timeline)

Note: API does NOT return media (images/videos) in responses.
Only entities.hashtags/urls/user_mentions are included.
For full media, use GraphQL secondary fetch via _fetch_via_graphql().
"""

import time
import requests
from loguru import logger
from typing import Dict, Any, Optional, List

from feedgrab.config import x_paid_api, x_paid_api_key
from feedgrab.utils import http_client

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BASE_URLS = {
    "twitterapi.io": "https://api.twitterapi.io",
    "blipbird": "https://api.blipbird.com",
}
ADVANCED_SEARCH_ENDPOINT = "/twitter/tweet/advanced_search"
USER_LAST_TWEETS_ENDPOINT = "/twitter/user/last_tweets"

DEFAULT_TIMEOUT = 30  # seconds
MAX_RETRIES = 3
RETRY_DELAY = 5  # seconds


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _get_headers(provider: str) -> dict:
    """Use only the credential bound to the selected host."""
    api_key = x_paid_api_key(provider)
    if not api_key:
        if provider == "blipbird":
            raise RuntimeError("请在 .env 中设置 BLIPBIRD_API_KEY")
        raise RuntimeError("TwitterAPI.io 已停服。可配置 X_PAID_API=blipbird 和 BLIPBIRD_API_KEY")
    return {
        "X-API-Key": api_key,
        "Content-Type": "application/json",
    }


def _request_with_retry(
    endpoint: str,
    params: Optional[dict] = None,
    max_retries: int = MAX_RETRIES,
    retry_delay: float = RETRY_DELAY,
) -> Optional[dict]:
    """Execute HTTP GET request with retry logic.

    Handles:
        - Connection errors → retry
        - 429 Rate Limit → retry with exponential backoff
        - 401/403 Auth errors → raise immediately
        - 5xx Server errors → retry
        - 4xx Other → raise immediately

    Returns:
        Parsed JSON dict, or None if all retries failed.
    """
    provider = x_paid_api()
    url = BASE_URLS[provider] + endpoint
    headers = _get_headers(provider)

    for attempt in range(max_retries + 1):
        try:
            resp = http_client.get(
                url,
                params=params,
                headers=headers,
                timeout=DEFAULT_TIMEOUT,
                allow_redirects=False,
            )

            # Never forward a key through a redirect or retry a retired service.
            if provider == "twitterapi.io" and resp.status_code == 410:
                raise RuntimeError(
                    "TwitterAPI.io 已永久停服 (HTTP 410)。可配置 X_PAID_API=blipbird "
                    "和 BLIPBIRD_API_KEY，或移除旧密钥并使用 GraphQL。"
                )
            if 300 <= resp.status_code < 400 or resp.status_code in (401, 402, 403):
                raise RuntimeError(f"{provider} 请求失败 (HTTP {resp.status_code})")

            # Rate limit — retry with backoff
            if resp.status_code == 429:
                wait = retry_delay * (2 ** attempt)
                logger.warning(
                    f"[TwitterAPI] 频率限制 (429)，{wait:.0f}秒后重试 "
                    f"({attempt + 1}/{max_retries + 1})"
                )
                if attempt < max_retries:
                    time.sleep(wait)
                    continue
                return None

            # Server error — retry
            if resp.status_code >= 500:
                logger.warning(
                    f"[TwitterAPI] 服务器错误 (HTTP {resp.status_code})，"
                    f"{retry_delay}秒后重试 ({attempt + 1}/{max_retries + 1})"
                )
                if attempt < max_retries:
                    time.sleep(retry_delay)
                    continue
                return None

            # Other 4xx — don't retry
            if resp.status_code >= 400:
                logger.error(
                    f"[TwitterAPI] 请求失败 (HTTP {resp.status_code}): "
                    f"{resp.text[:200]}"
                )
                return None

            # Success
            data = resp.json()

            # An error envelope must not mark the discovery cache complete.
            if provider == "blipbird":
                if not isinstance(data, dict) or data.get("status") == "error":
                    raise RuntimeError("Blipbird 请求失败，请检查密钥、余额及查询参数")
                page = data.get("data") if endpoint == USER_LAST_TWEETS_ENDPOINT else data
                if not isinstance(page, dict) or not isinstance(page.get("tweets"), list):
                    raise RuntimeError("Blipbird 响应缺少推文列表")

            # Check API-level error
            if data.get("status") == "error":
                logger.error(
                    f"[TwitterAPI] API 返回错误: {data.get('message', 'unknown')}"
                )
                return None

            return data

        except requests.exceptions.ConnectionError as e:
            logger.warning(
                f"[TwitterAPI] 连接失败: {e}，"
                f"{retry_delay}秒后重试 ({attempt + 1}/{max_retries + 1})"
            )
            if attempt < max_retries:
                time.sleep(retry_delay)
            else:
                return None

        except requests.exceptions.Timeout:
            logger.warning(
                f"[TwitterAPI] 请求超时，"
                f"{retry_delay}秒后重试 ({attempt + 1}/{max_retries + 1})"
            )
            if attempt < max_retries:
                time.sleep(retry_delay)
            else:
                return None

        except requests.exceptions.JSONDecodeError:
            logger.warning(
                f"[TwitterAPI] JSON 解析失败，"
                f"{retry_delay}秒后重试 ({attempt + 1}/{max_retries + 1})"
            )
            if attempt < max_retries:
                time.sleep(retry_delay)
            else:
                return None

    return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def search_tweets(
    query: str,
    query_type: str = "Latest",
    cursor: str = "",
) -> Optional[dict]:
    """Execute Advanced Search API call.

    Args:
        query: Search query string (e.g. "from:username since:2025-01-01")
               Supports all Twitter advanced search operators.
        query_type: "Latest" (chronological) or "Top" (relevance)
        cursor: Pagination cursor from previous response. Empty for first page.

    Returns:
        API response dict with 'tweets', 'has_next_page', 'next_cursor'
        or None on failure.
    """
    params = {
        "query": query,
        "queryType": query_type,
    }
    if cursor:
        params["cursor"] = cursor

    return _request_with_retry(ADVANCED_SEARCH_ENDPOINT, params=params)


def get_user_last_tweets(
    user_name: str,
    cursor: str = "",
    include_replies: bool = False,
) -> Optional[dict]:
    """Fetch user's latest tweets via User Last Tweets API.

    Args:
        user_name: Twitter handle (without @)
        cursor: Pagination cursor. Empty for first page.
        include_replies: Whether to include replies (default False)

    Returns:
        API response dict with 'tweets', 'has_next_page', 'next_cursor'
        or None on failure.
    """
    params = {
        "userName": user_name,
        "includeReplies": str(include_replies).lower(),
    }
    if cursor:
        params["cursor"] = cursor

    return _request_with_retry(USER_LAST_TWEETS_ENDPOINT, params=params)


# ---------------------------------------------------------------------------
# Data parsing — convert API tweet to extract_tweet_data() compatible format
# ---------------------------------------------------------------------------

def parse_api_tweet(raw: dict) -> dict:
    """Parse a single tweet from TwitterAPI.io response into internal format.

    Maps TwitterAPI.io fields to the same dict structure as
    extract_tweet_data() from twitter_graphql.py, enabling reuse of
    _classify_tweet(), _build_single_tweet_data(), from_twitter(), etc.

    CRITICAL: API does NOT return media (images/videos).
    images/videos will be empty lists. Set _from_api=True for downstream
    detection.

    Args:
        raw: Single tweet object from API response 'tweets' array.

    Returns:
        Dict matching extract_tweet_data() output format.
    """
    author_info = raw.get("author") or {}

    # Extract hashtags from entities
    entities = raw.get("entities") or {}
    hashtags = [
        h.get("text", "")
        for h in entities.get("hashtags", [])
        if h.get("text")
    ]

    # Extract quoted tweet
    quoted_tweet = None
    qt_raw = raw.get("quoted_tweet")
    if qt_raw and isinstance(qt_raw, dict):
        qt_author = qt_raw.get("author") or {}
        quoted_tweet = {
            "id": qt_raw.get("id", ""),
            "text": qt_raw.get("text", ""),
            "author": qt_author.get("userName", ""),
            "author_name": qt_author.get("name", ""),
        }

    # Expand t.co URLs in text
    text = raw.get("text", "")
    for url_entity in entities.get("urls", []):
        short_url = url_entity.get("url", "")
        expanded = url_entity.get("expanded_url") or url_entity.get("expandedUrl", "")
        if short_url and expanded and short_url in text:
            text = text.replace(short_url, expanded)

    return {
        "id": raw.get("id", ""),
        "rest_id": raw.get("id", ""),
        "text": text,
        "author": author_info.get("userName", ""),
        "author_name": author_info.get("name", ""),
        "user_id": author_info.get("id", ""),
        "conversation_id": raw.get("conversationId", raw.get("conversation_id", "")),
        "in_reply_to_user_id": raw.get("inReplyToUserId", raw.get("in_reply_to_user_id", "")),
        "in_reply_to_status_id": raw.get("inReplyToId", raw.get("in_reply_to_status_id", "")),
        "created_at": raw.get("createdAt", raw.get("created_at", "")),
        "images": [],       # API does NOT return media
        "videos": [],       # API does NOT return media
        "quoted_tweet": quoted_tweet,
        "article": {},      # API does NOT return article data
        "hashtags": hashtags,
        "likes": raw.get("likeCount", 0),
        "retweets": raw.get("retweetCount", 0),
        "replies": raw.get("replyCount", 0),
        "bookmarks": raw.get("bookmarkCount", 0),
        "views": str(raw.get("viewCount", 0)),
        "_is_retweet": raw.get("retweeted_tweet") is not None,
        "_is_reply": raw.get("isReply", False),
        "_from_api": True,
        "_raw_result": raw,
    }
