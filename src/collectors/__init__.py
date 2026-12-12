"""L2 Golden Four pure-text collectors and resilience manager."""

from src.collectors.base import (
    BaseCollector,
    CollectorRateLimitError,
    FetchError,
    SSRFError,
    compute_cooldown_ms,
)
from src.collectors.manager import CollectorManager
from src.collectors.reddit_hn import CommentNode, RedditHnCollector, passes_maturity_gate, serialize_thread
from src.collectors.rss import RssCollector
from src.collectors.url_fetcher import (
    SafeNetworkBackend,
    UrlFetcher,
    build_safe_http_client,
    html_to_clean_text,
    validate_public_url,
)
from src.collectors.youtube import YouTubeCollector, serialize_transcript

__all__ = [
    "BaseCollector",
    "CollectorManager",
    "CollectorRateLimitError",
    "CommentNode",
    "FetchError",
    "RedditHnCollector",
    "RssCollector",
    "SSRFError",
    "SafeNetworkBackend",
    "UrlFetcher",
    "YouTubeCollector",
    "build_safe_http_client",
    "compute_cooldown_ms",
    "html_to_clean_text",
    "passes_maturity_gate",
    "serialize_thread",
    "serialize_transcript",
    "validate_public_url",
]
