import json
import threading
import time
from typing import Any, Optional, Tuple
from app.core.config import settings
from app.core.logging_config import logger

try:
    import redis  # type: ignore
except ImportError:
    redis = None  # type: ignore


class CacheService:
    """
    Unified Redis + In-Memory TTL fallback cache, JWT blocklist, and sliding-window rate limiter store.
    Connects lazily to settings.REDIS_URL when available and degrades cleanly to thread-safe memory
    when Redis is offline or unconfigured (e.g. local Windows/SQLite development).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._memory_kv: dict[str, tuple[str, Optional[float]]] = {}
        self._client: Optional[Any] = None
        self._last_probe_ts: float = 0.0
        self._probe_interval_sec: float = 60.0
        self._warned_offline: bool = False

    def _get_redis(self) -> Optional[Any]:
        if redis is None or not settings.REDIS_URL:
            return None
        now = time.time()
        with self._lock:
            if self._client is not None:
                return self._client
            if (now - self._last_probe_ts) < self._probe_interval_sec:
                return None
            self._last_probe_ts = now
            try:
                client = redis.from_url(
                    settings.REDIS_URL,
                    decode_responses=True,
                    socket_connect_timeout=0.1,
                    socket_timeout=0.2,
                )
                client.ping()
                self._client = client
                self._warned_offline = False
                logger.info(f"Connected to Redis backend at {settings.REDIS_URL}")
                return self._client
            except Exception as exc:
                self._client = None
                if not self._warned_offline:
                    logger.warning(f"Redis unavailable ({exc}); using in-memory fallback cache.")
                    self._warned_offline = True
                return None

    def _handle_redis_failure(self, exc: Exception) -> None:
        with self._lock:
            self._client = None
            self._last_probe_ts = time.time()
        if not self._warned_offline:
            logger.warning(f"Redis operation failed ({exc}); falling back to in-memory cache.")
            self._warned_offline = True

    def is_redis_connected(self) -> bool:
        client = self._get_redis()
        if not client:
            return False
        try:
            client.ping()
            return True
        except Exception as exc:
            self._handle_redis_failure(exc)
            return False

    def get(self, key: str) -> Optional[str]:
        client = self._get_redis()
        if client is not None:
            try:
                return client.get(key)
            except Exception as exc:
                self._handle_redis_failure(exc)

        now = time.time()
        with self._lock:
            item = self._memory_kv.get(key)
            if item is None:
                return None
            val, exp = item
            if exp is not None and exp <= now:
                del self._memory_kv[key]
                return None
            return val

    def set(self, key: str, value: str, ttl_seconds: Optional[int] = None) -> None:
        client = self._get_redis()
        if client is not None:
            try:
                if ttl_seconds and ttl_seconds > 0:
                    client.setex(key, ttl_seconds, value)
                else:
                    client.set(key, value)
                return
            except Exception as exc:
                self._handle_redis_failure(exc)

        exp = (time.time() + ttl_seconds) if (ttl_seconds and ttl_seconds > 0) else None
        with self._lock:
            self._memory_kv[key] = (value, exp)

    def delete(self, key: str) -> None:
        client = self._get_redis()
        if client is not None:
            try:
                client.delete(key)
            except Exception as exc:
                self._handle_redis_failure(exc)
        with self._lock:
            self._memory_kv.pop(key, None)

    def delete_prefix(self, prefix: str) -> None:
        client = self._get_redis()
        if client is not None:
            try:
                keys = list(client.scan_iter(match=f"{prefix}*", count=200))
                if keys:
                    client.delete(*keys)
            except Exception as exc:
                self._handle_redis_failure(exc)
        with self._lock:
            for k in [k for k in self._memory_kv.keys() if k.startswith(prefix)]:
                del self._memory_kv[k]

    def get_json(self, key: str) -> Optional[Any]:
        raw = self.get(key)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None

    def set_json(self, key: str, data: Any, ttl_seconds: int = 60) -> None:
        try:
            serialized = json.dumps(data, default=str)
            self.set(key, serialized, ttl_seconds=ttl_seconds)
        except Exception as exc:
            logger.warning(f"Cache serialization failed for {key}: {exc}")

    def check_rate_limit(self, key: str, max_requests: int, window_seconds: int) -> Optional[Tuple[bool, int, int]]:
        """
        Distributed sliding-window rate limit check in Redis.
        Returns None when Redis is unavailable so caller can fall back cleanly.
        """
        client = self._get_redis()
        if client is None:
            return None
        redis_key = f"logiagent:ratelimit:{key}"
        now = time.time()
        window_start = now - window_seconds
        member = f"{now}:{time.perf_counter_ns()}"
        try:
            pipe = client.pipeline()
            pipe.zremrangebyscore(redis_key, 0, window_start)
            pipe.zcard(redis_key)
            _, current_count = pipe.execute()

            if int(current_count) < max_requests:
                pipe = client.pipeline()
                pipe.zadd(redis_key, {member: now})
                pipe.expire(redis_key, window_seconds + 5)
                pipe.execute()
                remaining = max(0, max_requests - int(current_count) - 1)
                return True, remaining, 0

            oldest = client.zrange(redis_key, 0, 0, withscores=True)
            retry_after = max(1, int((oldest[0][1] + window_seconds) - now)) if oldest else window_seconds
            return False, 0, retry_after
        except Exception as exc:
            self._handle_redis_failure(exc)
            return None


cache_service = CacheService()


def invalidate_analytics_cache() -> None:
    cache_service.delete_prefix("logiagent:analytics:")
