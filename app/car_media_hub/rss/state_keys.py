"""The state keys under which the RSS source remembers what it handled: one per file URL and one per feed item."""
from __future__ import annotations

import hashlib


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def url_key(prefix: str, url: str) -> str:
    """State key remembering that a file URL was handled."""
    return f"{prefix}:url:{_sha256(url)}"


def item_key(prefix: str, item_id: str) -> str:
    """State key remembering that a feed item was handled completely."""
    return f"{prefix}:item:{_sha256(item_id)}"
