"""runtime."""

import os
import asyncio
import hashlib
import logging
import time
import weakref
from typing import Any, Optional
import httpx
from . import config
from .config import _CACHE_MAX_ENTRIES


MAX_CONCURRENT_REQUESTS = int(os.getenv("MAX_CONCURRENT_REQUESTS", "5"))
_SLOT_LIMITS = {
    "request": MAX_CONCURRENT_REQUESTS,
    "overpass": int(os.getenv("OVERPASS_CONCURRENCY", "2")),
    "commons": int(os.getenv("COMMONS_CONCURRENCY", "4")),
    "web_image": int(os.getenv("WEB_IMAGE_CONCURRENCY", "4")),
    "download": int(os.getenv("DOWNLOAD_CONCURRENCY", "6")),
    # OpenTopoData (the elevation fallback) allows one call per second.
    "elevation": 1,
    # Nominatim's usage policy is one request per second; never raise this.
    "nominatim": 1,
}
_loop_slots: "weakref.WeakKeyDictionary[Any, dict[str, asyncio.Semaphore]]" = weakref.WeakKeyDictionary()


def _slot(name: str) -> asyncio.Semaphore:
    """Concurrency gate `name`, scoped to the running event loop."""
    loop = asyncio.get_running_loop()
    per_loop = _loop_slots.get(loop)
    if per_loop is None:
        per_loop = {}
        _loop_slots[loop] = per_loop
    sem = per_loop.get(name)
    if sem is None:
        sem = asyncio.Semaphore(_SLOT_LIMITS[name])
        per_loop[name] = sem
    return sem
# Bing image search is scraped, not a keyed API; keep its fan-out modest.
# Bing's own cached copy (~474 px wide, on bing.net) of each result image,

logger = logging.getLogger("map_api")

# ── Upstream failure visibility ───────────────────────────────────────────────

def _describe(exc: BaseException) -> str:
    """Short, log-friendly description of an upstream failure."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code} from {exc.request.url.host}"
    if isinstance(exc, httpx.TimeoutException):
        return f"timeout ({type(exc).__name__})"
    return f"{type(exc).__name__}: {exc}"


# Strong references to in-flight background work; asyncio only holds weak ones,
# so a task that nothing references can be garbage-collected mid-run.
_background_tasks: "set[asyncio.Task]" = set()


def _spawn_background(coro, label: str) -> None:
    """Run `coro` detached from the response, logging any failure."""
    task = asyncio.ensure_future(coro)
    _background_tasks.add(task)

    def _finished(done: asyncio.Task) -> None:
        _background_tasks.discard(done)
        if not done.cancelled() and (exc := done.exception()) is not None:
            logger.warning("%s failed: %s", label, _describe(exc))

    task.add_done_callback(_finished)


def _unwrap(result: Any, default: Any, label: str) -> Any:
    """Unpack one `asyncio.gather(return_exceptions=True)` slot.

    Degrading to a default keeps one broken upstream from failing the whole
    request, but the failure is logged — otherwise an Overpass 502 and a genuine
    OSM data gap produce byte-identical responses, and there is no way to tell
    an empty field from a broken one.
    """
    if isinstance(result, BaseException):
        logger.warning("%s failed: %s", label, _describe(result))
        return default
    return default if result is None else result


# ── Upstream cache ────────────────────────────────────────────────────────────

_cache: "dict[str, tuple[float, Any]]" = {}
_cache_inflight: "dict[str, asyncio.Future]" = {}
_cache_stats = {"hit": 0, "miss": 0, "coalesced": 0}


def _cache_upstream(fn):
    """Memoise an async upstream fetch for CACHE_TTL_SECONDS.

    Also coalesces concurrent identical calls onto a single in-flight request,
    so simultaneous requests for the same park issue one upstream fetch rather
    than N. Failures are never cached — a 502 must not pin an empty result for
    a whole day.
    """
    async def wrapper(*args, **kwargs):
        if config.CACHE_TTL_SECONDS <= 0:
            return await fn(*args, **kwargs)

        # args[0] is the httpx client; its identity varies per request.
        # Hash the argument repr: _fetch_elevations receives full trail geometry,
        # so an un-hashed key would be hundreds of KB per entry.
        digest = hashlib.sha256(
            f"{args[1:]!r}|{sorted(kwargs.items())!r}".encode("utf-8", "replace")
        ).hexdigest()
        key = f"{fn.__name__}|{digest}"
        now = time.monotonic()

        cached = _cache.get(key)
        if cached is not None and now - cached[0] < config.CACHE_TTL_SECONDS:
            _cache_stats["hit"] += 1
            return cached[1]

        inflight = _cache_inflight.get(key)
        if inflight is not None:
            _cache_stats["coalesced"] += 1
            return await asyncio.shield(inflight)

        _cache_stats["miss"] += 1
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        _cache_inflight[key] = future
        try:
            value = await fn(*args, **kwargs)
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)
                # Mark it retrieved: with no coalesced waiter nothing awaits
                # this future, and asyncio would log it as never-retrieved.
                future.add_done_callback(lambda f: f.exception())
            _cache_inflight.pop(key, None)
            raise
        else:
            _cache[key] = (now, value)
            if len(_cache) > _CACHE_MAX_ENTRIES:
                for stale in sorted(_cache, key=lambda k: _cache[k][0])[:len(_cache) // 4]:
                    _cache.pop(stale, None)
            if not future.done():
                future.set_result(value)
            _cache_inflight.pop(key, None)
            return value

    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    wrapper.__wrapped__ = fn
    return wrapper
