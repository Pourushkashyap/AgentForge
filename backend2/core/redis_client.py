"""Centralized Redis access for AgentForge coordination data.

Redis holds *execution* metadata only: job state mirrors, generation-stage
checkpoints, distributed job locks and idempotency claims. Disk (job.json /
checkpoint.json / generated files) and Supabase remain the persistent
source of truth — if Redis is disabled or unreachable, every operation here
degrades to a logged no-op and the server keeps working disk-only. Nothing
in this module ever raises to its caller.

Config (env): REDIS_ENABLED, REDIS_URL (or REDIS_HOST/REDIS_PORT/REDIS_DB/
REDIS_PASSWORD/REDIS_USERNAME), REDIS_SOCKET_TIMEOUT, REDIS_LOCK_TTL.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from typing import Any

logger = logging.getLogger("agentforge.redis")

PREFIX = "agentforge:"
JOB_STATE_TTL = 24 * 3600          # execution mirror; disk is authoritative
STAGE_TTL = 7 * 24 * 3600          # checkpoint mirror kept for resume UX
IDEMPOTENCY_TTL = 7 * 24 * 3600

_RELEASE_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)
_EXTEND_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('pexpire', KEYS[1], ARGV[2]) else return 0 end"
)


def _env_bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, "1" if default else "0").strip().lower() in ("1", "true", "yes", "on")


class RedisService:
    """Thin, never-raising wrapper around a redis-py client."""

    def __init__(self, client: Any | None = None, *, enabled: bool | None = None,
                 url: str | None = None, socket_timeout: float | None = None):
        self._client = client
        self._url = url or os.getenv("REDIS_URL", "")
        self._socket_timeout = socket_timeout or float(os.getenv("REDIS_SOCKET_TIMEOUT", "2"))
        self.enabled = _env_bool("REDIS_ENABLED") if enabled is None else enabled
        if client is not None:
            self.enabled = True
        self._down_until = 0.0
        self._failures = 0
        self._warned_at = 0.0

    # -- connection ---------------------------------------------------------
    def _warn(self, msg: str) -> None:
        now = time.monotonic()
        if now - self._warned_at > 30:  # throttle: at most one line per 30s
            self._warned_at = now
            logger.warning("Redis unavailable (%s); continuing disk-only.", msg)

    def _connect(self):
        if self._client is not None:
            return self._client
        if not self.enabled:
            return None
        if time.monotonic() < self._down_until:
            return None
        try:
            import redis as redis_lib
        except ImportError:
            self._warn("redis-py not installed (pip install redis)")
            self.enabled = False
            return None
        try:
            if self._url:
                client = redis_lib.Redis.from_url(
                    self._url, socket_timeout=self._socket_timeout,
                    socket_connect_timeout=self._socket_timeout,
                    decode_responses=True, health_check_interval=30)
            else:
                client = redis_lib.Redis(
                    host=os.getenv("REDIS_HOST", "127.0.0.1"),
                    port=int(os.getenv("REDIS_PORT", "6379")),
                    db=int(os.getenv("REDIS_DB", "0")),
                    username=os.getenv("REDIS_USERNAME") or None,
                    password=os.getenv("REDIS_PASSWORD") or None,
                    socket_timeout=self._socket_timeout,
                    socket_connect_timeout=self._socket_timeout,
                    decode_responses=True, health_check_interval=30)
            client.ping()
        except Exception as exc:  # connection refused, DNS, auth, ...
            self._failures += 1
            self._down_until = time.monotonic() + min(2 ** self._failures, 30)
            self._warn(str(exc)[:200])
            return None
        self._client = client
        self._failures = 0
        logger.info("Redis connected.")
        return client

    def _safe(self, fn, default=None):
        client = self._connect()
        if client is None:
            return default
        try:
            return fn(client)
        except Exception as exc:
            self._client = None
            self._down_until = time.monotonic() + min(2 ** (self._failures + 1), 30)
            self._failures += 1
            self._warn(str(exc)[:200])
            return default

    # -- health ---------------------------------------------------------------
    def health(self) -> dict[str, Any]:
        if not self.enabled:
            return {"enabled": False, "status": "disabled"}
        ok = self._safe(lambda c: bool(c.ping()), default=False)
        return {"enabled": True, "status": "ok" if ok else "down"}

    # -- job execution state ----------------------------------------------------
    def set_job_state(self, job_id: str, fields: dict[str, Any],
                      ttl: int = JOB_STATE_TTL) -> bool:
        mapping = {str(k): (v if isinstance(v, str) else json.dumps(v, default=str))
                   for k, v in fields.items()}
        return bool(self._safe(
            lambda c: c.hset(f"{PREFIX}job:{job_id}:state", mapping=mapping) is not None
            and c.expire(f"{PREFIX}job:{job_id}:state", ttl), default=False))

    def get_job_state(self, job_id: str) -> dict[str, str] | None:
        data = self._safe(lambda c: c.hgetall(f"{PREFIX}job:{job_id}:state"))
        return data or None

    def delete_job_state(self, job_id: str) -> None:
        self._safe(lambda c: c.delete(f"{PREFIX}job:{job_id}:state"))

    def delete_project_state(self, project_id: str) -> None:
        """Drop execution + stage mirrors for a deleted project (best effort)."""
        self._safe(lambda c: c.delete(f"{PREFIX}job:{project_id}:state",
                                      f"{PREFIX}project:{project_id}:stages"))

    # -- generation stage checkpoints (mirror; disk stays authoritative) --------
    def set_stage_state(self, project_id: str, stages: list[dict[str, Any]],
                        current_stage: str | None = None,
                        ttl: int = STAGE_TTL) -> bool:
        payload = json.dumps({"project_id": project_id, "stages": stages,
                              "current_stage": current_stage}, default=str)
        return bool(self._safe(
            lambda c: c.set(f"{PREFIX}project:{project_id}:stages", payload, ex=ttl),
            default=False))

    def get_stage_state(self, project_id: str) -> dict[str, Any] | None:
        raw = self._safe(lambda c: c.get(f"{PREFIX}project:{project_id}:stages"))
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return None

    # -- idempotency --------------------------------------------------------------
    def claim_idempotency(self, key: str | None, job_id: str,
                          ttl: int = IDEMPOTENCY_TTL) -> str | None:
        """Claim a client idempotency key.

        Returns the pre-existing job_id when the key was already claimed by
        another submission, or None when this call claimed it (or Redis is
        unavailable — the in-process map remains the fallback).
        """
        if not key:
            return None
        rkey = f"{PREFIX}idempotency:{key}"

        def _claim(c):
            if c.set(rkey, job_id, nx=True, ex=ttl):
                return None
            return c.get(rkey)

        return self._safe(_claim, default=None)

    def idempotency_lookup(self, key: str) -> str | None:
        return self._safe(lambda c: c.get(f"{PREFIX}idempotency:{key}"))

    # -- distributed locks -----------------------------------------------------------
    def acquire_lock(self, name: str, ttl: int | None = None) -> str | None:
        ttl = ttl or int(os.getenv("REDIS_LOCK_TTL", "300"))
        token = uuid.uuid4().hex
        ok = self._safe(lambda c: c.set(f"{PREFIX}lock:{name}", token,
                                        nx=True, px=int(ttl * 1000)))
        return token if ok else None

    def extend_lock(self, name: str, token: str | None, ttl: int | None = None) -> bool:
        if not token:
            return False
        ttl = ttl or int(os.getenv("REDIS_LOCK_TTL", "300"))
        return bool(self._safe(lambda c: c.eval(
            _EXTEND_LUA, 1, f"{PREFIX}lock:{name}", token, int(ttl * 1000)),
            default=False))

    def release_lock(self, name: str, token: str | None) -> None:
        if not token:
            return
        self._safe(lambda c: c.eval(_RELEASE_LUA, 1, f"{PREFIX}lock:{name}", token))


_service: RedisService | None = None


def get_redis_service() -> RedisService:
    global _service
    if _service is None:
        _service = RedisService()
    return _service


def reset_redis_service() -> None:
    """Test hook: drop the singleton so env changes take effect."""
    global _service
    _service = None
