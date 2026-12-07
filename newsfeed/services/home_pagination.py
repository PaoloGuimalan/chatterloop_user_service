"""Continue through the Home sources independently of recorded post views."""

from dataclasses import dataclass, field
import re
from uuid import uuid4

from django.core.cache import cache
from rest_framework.exceptions import APIException, ValidationError


FRIENDS = "friends"
TRENDING = "trending"
CURSOR_TTL = 30 * 60
TRENDING_LIMIT = 100
SCAN_BATCH_SIZE = 100


class ExpiredHomeCursor(APIException):
    status_code = 410
    default_detail = "This feed has expired. Refresh to load a new feed."


class HomeCursorUnavailable(APIException):
    status_code = 503
    default_detail = "The feed is temporarily unavailable."


@dataclass
class HomeFeedCursor:
    page_size: int
    trending_ids: list[str] | None = None
    friend_after: str | None = None
    friends_exhausted: bool = False
    friend_buffer: list[tuple] = field(default_factory=list)
    trending_offset: int = 0
    next_source: str = FRIENDS
    delivered_trending_ids: set[str] = field(default_factory=set)

    @classmethod
    def load(cls, entity_id, token):
        if not re.fullmatch(r"[0-9a-f]{32}", token):
            raise ValidationError({"cursor": "Invalid feed cursor."})
        data = cache.get(cls._cache_key(entity_id, token))
        if data is None:
            raise ExpiredHomeCursor()
        return cls(**data)

    @staticmethod
    def _cache_key(entity_id, token):
        return f"newsfeed:home:v1:{entity_id}:{token}"

    def save(self, entity_id):
        token = uuid4().hex
        if not cache.add(self._cache_key(entity_id, token), vars(self), CURSOR_TTL):
            raise HomeCursorUnavailable()
        return token

    def _candidates(self, source, size, fetch_friends, fetch_trending):
        if source == FRIENDS:
            needed = size - len(self.friend_buffer)
            if needed > 0 and not self.friends_exhausted:
                rows = fetch_friends(needed, self.friend_after)
                if rows:
                    self.friend_after = next(reversed(rows))
                    self.friend_buffer.extend(rows.items())
                else:
                    self.friends_exhausted = True
            return self.friend_buffer[:size]

        if self.trending_ids is None:
            self.trending_ids = list(dict.fromkeys(map(str, fetch_trending())))
            self.delivered_trending_ids.intersection_update(self.trending_ids)
        end = self.trending_offset + size
        return [(pid, None) for pid in self.trending_ids[self.trending_offset:end]]

    def _advance(self, source, count):
        if source == FRIENDS:
            self.friend_buffer = self.friend_buffer[count:]
        else:
            self.trending_offset += count

    def read_page(self, fetch_friends, fetch_trending, load_cards):
        """Return a page and prove continuation by finding one more visible post."""
        first = self.next_source
        self.next_source = TRENDING if first == FRIENDS else FRIENDS
        sources = (first, self.next_source)
        size = self.page_size + 1
        posts = []
        reasons = {}

        while True:
            scanned = False
            for source in sources:
                candidates = self._candidates(source, size, fetch_friends, fetch_trending)
                if not candidates:
                    continue
                scanned = True
                ids = [pid for pid, _ in candidates if pid not in self.delivered_trending_ids]
                cards = {}
                if ids:
                    for post in load_cards(ids, source):
                        cards.setdefault(str(post.pk), post)
                for index, (pid, reason) in enumerate(candidates):
                    if pid not in cards:
                        continue
                    if len(posts) == self.page_size:
                        # Leave the lookahead for the next page to recheck.
                        self._advance(source, index)
                        return posts, reasons, True
                    posts.append(cards[pid])
                    if reason is not None:
                        reasons[pid] = reason
                    if self.trending_ids is None or pid in self.trending_ids:
                        self.delivered_trending_ids.add(pid)
                self._advance(source, len(candidates))
            if not scanned:
                return posts, reasons, False
            # Wider reads make progress through filtered candidates without
            # paying for a large scan on a typical full page.
            size = SCAN_BATCH_SIZE
