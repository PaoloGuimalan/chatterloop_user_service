from datetime import UTC, datetime, timedelta
from math import ceil
from uuid import uuid4

from django.core.cache import caches
from django_redis import get_redis_connection
from redis.exceptions import RedisError

from ..errors import MapsServiceError


# Leave headroom below the Geoapify free plan's account limits.
_DAILY_CREDIT_BUDGET = 2400
_REQUESTS_PER_SECOND = 4


_RESERVE = """
local credits = tonumber(redis.call('GET', KEYS[1]) or '0')
local cost = tonumber(ARGV[5])
if credits + cost > tonumber(ARGV[1]) then
    return tonumber(ARGV[3])
end

local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000000 + tonumber(time[2])
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now - 1000000)
if redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[2]) then
    return 1
end

redis.call('ZADD', KEYS[2], now, ARGV[4])
redis.call('EXPIRE', KEYS[2], 2)
redis.call('INCRBY', KEYS[1], cost)
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]) + 60)
return 0
"""


class GeoapifyQuota:
    def __init__(self):
        self.connection = get_redis_connection("default")
        cache = caches["default"]
        now = datetime.now(UTC)
        tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        self.seconds_to_reset = ceil((tomorrow - now).total_seconds())
        self.daily_key = cache.make_key(f"maps:{{geoapify}}:credits:{now.date()}")
        self.recent_key = cache.make_key("maps:{geoapify}:recent")

    def reserve(self, credits):
        try:
            retry_after = self.connection.eval(
                _RESERVE, 2, self.daily_key, self.recent_key,
                _DAILY_CREDIT_BUDGET,
                _REQUESTS_PER_SECOND,
                self.seconds_to_reset,
                uuid4().hex,
                credits,
            )
        except RedisError:
            raise MapsServiceError("unavailable", "Map requests are temporarily unavailable.", 503) from None
        if retry_after:
            raise MapsServiceError(
                "rate_limited", "The map request limit has been reached.", 429, retry_after=retry_after,
            )

    def record_route_distance(self, distance_meters):
        extra_credits = int(distance_meters // 500_000)
        if extra_credits:
            try:
                # Continue to charge to the day on which the request started.
                self.connection.incrby(self.daily_key, extra_credits)
            except RedisError:
                raise MapsServiceError("unavailable", "Map requests are temporarily unavailable.", 503) from None
