"""Boundary module for GitHub API reads: disk caching, ETag revalidation, and rate-limit state."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar

_STATUS_LINE = re.compile(r"^HTTP/\d+(?:\.\d+)?\s+(\d{3})(?:\s+[^\r\n]*)?$")
_HEADER_SPLIT = re.compile(r"\r?\n\r?\n")
_HTTP_RATE_LIMIT_PHRASES = (
    "rate limit",
    "abuse detection",
    "rate_limited",
)
_CLI_RATE_LIMIT_PHRASES = (
    "api rate limit already exceeded",
    "secondary rate limit",
    "rate limit exceeded",
    "abuse detection",
    "rate_limited",
)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_TRANSIENT_TRANSPORT_PHRASES = (
    "tls handshake timeout",
    "i/o timeout",
    "connection reset",
    "unexpected eof",
    "stream error",
    "connection refused",
    "temporary failure in name resolution",
)
_REST_ATTEMPT_TIMEOUT = 20.0
_REST_MAX_ATTEMPTS = 3
_REST_RETRY_BACKOFF = 0.5
_UNCHANGED_MARGIN_SECONDS = 60.0
_FALLBACK_RESET_SECONDS = 60.0
_CLOCK_SKEW_SECONDS = 5.0
_CACHE_PRUNE_INTERVAL = 86400.0
_CACHE_MAX_AGE = 14 * 86400.0
_T = TypeVar("_T")


def _now(now: float | None = None) -> float:
    return time.time() if now is None else float(now)


def format_utc_hm(timestamp: float) -> str:
    """Format a POSIX timestamp as UTC HH:MMZ."""
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%H:%MZ")


@dataclass(frozen=True)
class CacheEntry:
    body: Any
    etag: str | None
    fresh: bool


@dataclass(frozen=True)
class RateLimit:
    resource: str
    limit: int
    remaining: int
    reset_at: float
    updated_at: float

    def format_reset(self) -> str:
        return format_utc_hm(self.reset_at)

    @classmethod
    def from_values(
        cls,
        resource: Any,
        limit: Any,
        remaining: Any,
        reset_at: Any,
        updated_at: Any,
    ) -> RateLimit | None:
        if not isinstance(resource, str) or not resource:
            return None
        parsed_limit = _parse_int(limit)
        parsed_remaining = _parse_int(remaining)
        parsed_reset = _parse_float(reset_at)
        parsed_updated = _parse_float(updated_at)
        if parsed_limit is None or parsed_remaining is None or parsed_reset is None or parsed_updated is None:
            return None
        return cls(
            resource=resource,
            limit=parsed_limit,
            remaining=parsed_remaining,
            reset_at=parsed_reset,
            updated_at=parsed_updated,
        )


class RateLimitError(RuntimeError):
    def __init__(
        self,
        resource: str,
        reset_at: float,
        remaining: int = 0,
        limit: int | None = None,
        detail: str = "",
    ) -> None:
        self.resource = resource
        self.reset_at = reset_at
        self.remaining = remaining
        self.limit = limit
        self.detail = detail
        super().__init__(f"GitHub {resource} API rate limited until {format_utc_hm(reset_at)}")


def state_root() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "ding/github"


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _atomic_write_json(path: Path, payload: Any) -> None:
    root = state_root()
    _ensure_dir(root)
    if path.parent != root:
        _ensure_dir(path.parent)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    return data if isinstance(data, dict) else None


def _cache_path(key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
    return state_root() / "cache" / f"{digest}.json"


def _safe_resource(resource: str, default: str = "core") -> str:
    cleaned = re.sub(r"[^a-z0-9_.-]+", "_", resource.strip().lower()).strip("_")
    return cleaned or default


def _rate_limit_path(resource: str) -> Path:
    return state_root() / f"rate-limit-{_safe_resource(resource)}.json"


def _lower_headers(headers: dict[str, str]) -> dict[str, str]:
    return headers if all(k.islower() for k in headers) else {k.lower(): v for k, v in headers.items()}


def _parse_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _parse_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        try:
            parsed = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return parsed if math.isfinite(parsed) else None


def _parse_iso_timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    ts = parsed.timestamp()
    return ts if math.isfinite(ts) else None


def parse_http_response(raw: str) -> tuple[int | None, dict[str, str], str]:
    """Parse `gh api -i` output into (status, lowercased headers, body), following redirect blocks."""
    if not raw.startswith("HTTP/"):
        return None, {}, raw
    status: int | None = None
    headers: dict[str, str] = {}
    rest = raw
    while rest.startswith("HTTP/"):
        match = _HEADER_SPLIT.search(rest)
        if match is None:
            header_block, body = rest, ""
        else:
            header_block, body = rest[: match.start()], rest[match.end() :]
        lines = header_block.splitlines()
        status_match = _STATUS_LINE.match(lines[0].strip()) if lines else None
        if status_match is None:
            return (status, headers, rest) if status is not None else (None, {}, raw)
        status = int(status_match.group(1))
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        rest = body
        if not (100 <= status < 200 or status in _REDIRECT_STATUSES):
            break
    return status, headers, rest


def rate_limit_from_headers(
    headers: dict[str, str],
    now: float,
    *,
    default_resource: str = "core",
) -> RateLimit | None:
    lower = _lower_headers(headers)
    resource = _safe_resource(lower.get("x-ratelimit-resource", ""), default=default_resource)
    return RateLimit.from_values(
        resource,
        lower.get("x-ratelimit-limit"),
        lower.get("x-ratelimit-remaining"),
        lower.get("x-ratelimit-reset"),
        now,
    )


def is_rate_limit_response(
    status: int | None,
    headers: dict[str, str],
    stderr: str,
    body: str = "",
) -> bool:
    lower = _lower_headers(headers)
    text = f"{stderr}\n{body}".lower()
    if status in {403, 429}:
        if lower.get("x-ratelimit-remaining", "").strip() == "0":
            return True
        if lower.get("retry-after", "").strip():
            return True
        return any(phrase in text for phrase in _HTTP_RATE_LIMIT_PHRASES)
    if status is None:
        return any(phrase in text for phrase in _CLI_RATE_LIMIT_PHRASES)
    return False


def read_cache_with_timestamp(key: str, *, ttl: float, now: float | None = None) -> tuple[CacheEntry, float] | None:
    """Like `read_cache`, also returning the cache entry's `validated_at` POSIX timestamp."""
    moment = _now(now)
    data = _read_json_dict(_cache_path(key))
    if data is None or data.get("key") != key or "body" not in data:
        return None
    validated_at = _parse_float(data.get("validated_at"))
    if validated_at is None:
        return None
    raw_etag = data.get("etag")
    etag = raw_etag if isinstance(raw_etag, str) and raw_etag else None
    fresh = ttl > 0 and 0 <= moment - validated_at < ttl
    return CacheEntry(body=data["body"], etag=etag, fresh=fresh), validated_at


def read_cache(key: str, *, ttl: float, now: float | None = None) -> CacheEntry | None:
    """Read a cached entry, or None on cache miss / corrupt payload.

    Stale entries still return their cached body and etag so callers can send If-None-Match.
    """
    found = read_cache_with_timestamp(key, ttl=ttl, now=now)
    return None if found is None else found[0]


def is_transient_transport_error(stderr: str) -> bool:
    """Whether a gh CLI failure with no HTTP status looks like a retryable transport drop."""
    lower = (stderr or "").lower()
    return any(phrase in lower for phrase in _TRANSIENT_TRANSPORT_PHRASES)


def retry_transient(
    call: Callable[[float], _T],
    *,
    timeout: float = 60.0,
    max_attempts: int = _REST_MAX_ATTEMPTS,
    attempt_timeout: float | None = None,
    backoff: float = _REST_RETRY_BACKOFF,
    should_retry_result: Callable[[_T], bool] | None = None,
) -> _T:
    """Run `call(timeout_seconds)`, retrying bounded transient transport errors and timeouts."""
    deadline = time.monotonic() + timeout
    for attempt in range(max_attempts):
        remaining = max(1.0, deadline - time.monotonic())
        this_timeout = (
            min(remaining, attempt_timeout)
            if attempt_timeout is not None and attempt < max_attempts - 1 and timeout > attempt_timeout
            else remaining
        )
        can_retry = attempt < max_attempts - 1
        try:
            value = call(this_timeout)
        except (subprocess.TimeoutExpired, ValueError) as exc:
            retryable = isinstance(exc, subprocess.TimeoutExpired) or is_transient_transport_error(str(exc))
            if can_retry and retryable and time.monotonic() < deadline - 1.0:
                time.sleep(backoff)
                continue
            raise
        if (
            should_retry_result is not None
            and should_retry_result(value)
            and can_retry
            and time.monotonic() < deadline - 1.0
        ):
            time.sleep(backoff)
            continue
        return value
    raise AssertionError("unreachable")  # pragma: no cover


def cached_issue_comments_page(
    repo: str,
    issue: dict[str, Any],
    page: int,
    *,
    now: float | None = None,
) -> list[dict[str, Any]] | None:
    """Return a disk-cached comment page when `issue` is provably unchanged since it was validated."""
    number = issue.get("number")
    total = issue.get("comments")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        return None
    if isinstance(total, bool) or not isinstance(total, int) or total <= 0 or page <= 0:
        return None
    expected = min(100, total - (page - 1) * 100)
    if expected <= 0:
        return None
    updated = _parse_iso_timestamp(issue.get("updated_at"))
    if updated is None:
        return None
    moment = _now(now)
    path = f"repos/{repo}/issues/{number}/comments?per_page=100&page={page}"
    found = read_cache_with_timestamp(f"rest:{path}", ttl=0.0, now=moment)
    if found is None:
        return None
    entry, validated_at = found
    if not (updated + _UNCHANGED_MARGIN_SECONDS <= validated_at <= moment + _CLOCK_SKEW_SECONDS):
        return None
    if not isinstance(entry.body, list) or len(entry.body) != expected:
        return None
    if not all(isinstance(item, dict) for item in entry.body):
        return None
    return entry.body


def _maybe_prune_cache() -> None:
    cache_dir = state_root() / "cache"
    marker = cache_dir / ".last-prune"
    wall = time.time()
    try:
        if marker.exists() and wall - marker.stat().st_mtime < _CACHE_PRUNE_INTERVAL:
            return
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)
        os.utime(marker, (wall, wall))
    except OSError:
        return
    for entry in cache_dir.glob("*.json"):
        try:
            if wall - entry.stat().st_mtime > _CACHE_MAX_AGE:
                entry.unlink()
        except OSError:
            continue


def write_cache(
    key: str,
    body: Any,
    *,
    etag: str | None = None,
    now: float | None = None,
) -> None:
    moment = _now(now)
    path = _cache_path(key)
    existing = _read_json_dict(path)
    if existing is not None and existing.get("key") == key and "body" in existing:
        existing_at = _parse_float(existing.get("validated_at"))
        if existing_at is not None and existing_at > moment:
            return
    payload = {
        "key": key,
        "etag": etag if isinstance(etag, str) and etag else None,
        "validated_at": moment,
        "body": body,
    }
    try:
        _atomic_write_json(path, payload)
    except OSError:
        return
    _maybe_prune_cache()


def cached_rate_limit(resource: str = "core") -> RateLimit | None:
    data = _read_json_dict(_rate_limit_path(resource))
    if data is None:
        return None
    return RateLimit.from_values(
        data.get("resource"),
        data.get("limit"),
        data.get("remaining"),
        data.get("reset_at"),
        data.get("updated_at"),
    )


_RATE_LIMIT_LOCK = threading.Lock()


def record_rate_limit(limit: RateLimit) -> None:
    with _RATE_LIMIT_LOCK:
        existing = cached_rate_limit(limit.resource)
        if existing is not None:
            if existing.updated_at > limit.updated_at:
                return
            if existing.reset_at == limit.reset_at and existing.remaining < limit.remaining:
                return
        try:
            _atomic_write_json(_rate_limit_path(limit.resource), asdict(limit))
        except OSError:
            return


def format_rate_limit_summary(now: float | None = None) -> str | None:
    moment = _now(now)
    core = cached_rate_limit("core")
    core = core if core is not None and core.reset_at > moment else None
    gql = cached_rate_limit("graphql")
    gql = gql if gql is not None and gql.reset_at > moment else None
    if core is not None:
        line = f"GitHub core API: {core.remaining}/{core.limit} remaining (resets {core.format_reset()})"
        if gql is not None:
            line += f"; graphql: {gql.remaining}/{gql.limit} (resets {gql.format_reset()})"
        return line
    if gql is not None:
        return f"GitHub graphql API: {gql.remaining}/{gql.limit} remaining (resets {gql.format_reset()})"
    return None


def _rate_limit_from_bucket(resource: str, bucket: Any, now: float) -> RateLimit | None:
    if not isinstance(bucket, dict):
        return None
    return RateLimit.from_values(
        resource,
        bucket.get("limit"),
        bucket.get("remaining"),
        bucket.get("reset"),
        now,
    )


def _rate_limit_from_graphql(rate_limit: Any, now: float) -> RateLimit | None:
    if not isinstance(rate_limit, dict):
        return None
    return RateLimit.from_values(
        "graphql",
        rate_limit.get("limit"),
        rate_limit.get("remaining"),
        _parse_iso_timestamp(rate_limit.get("resetAt")),
        now,
    )


def fetch_rate_limit(resource: str = "core", *, now: float | None = None) -> RateLimit | None:
    moment = _now(now)
    try:
        result = subprocess.run(
            ["gh", "api", "rate_limit"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            return None
        data = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    resources = data.get("resources") if isinstance(data, dict) else None
    if not isinstance(resources, dict):
        return None
    target = _safe_resource(resource)
    recorded: dict[str, RateLimit] = {}
    for name in dict.fromkeys(("core", "graphql", target)):
        parsed = _rate_limit_from_bucket(name, resources.get(name), moment)
        if parsed is not None:
            record_rate_limit(parsed)
            recorded[name] = parsed
    return recorded.get(target)


def resolve_rate_limit_error(
    status: int | None,
    headers: dict[str, str],
    stderr: str,
    body: str = "",
    *,
    default_resource: str = "core",
    now: float | None = None,
) -> RateLimitError:
    moment = _now(now)
    lower = _lower_headers(headers)
    resource = _safe_resource(lower.get("x-ratelimit-resource", ""), default=default_resource)
    limit = _parse_int(lower.get("x-ratelimit-limit"))
    remaining = _parse_int(lower.get("x-ratelimit-remaining"))
    reset_at = _parse_float(lower.get("x-ratelimit-reset"))
    retry_after = _parse_int(lower.get("retry-after"))

    if remaining is not None and remaining > 0:
        reset_at = moment + (max(0, retry_after) if retry_after is not None else _FALLBACK_RESET_SECONDS)
    elif retry_after is not None and reset_at is None:
        reset_at = moment + max(0, retry_after)

    if reset_at is None:
        fetched = fetch_rate_limit(resource, now=moment)
        if fetched is not None:
            if limit is None:
                limit = fetched.limit
            if fetched.remaining == 0 and fetched.reset_at > moment:
                reset_at = fetched.reset_at

    if limit is None or reset_at is None:
        cached = cached_rate_limit(resource)
        if cached is not None:
            if limit is None:
                limit = cached.limit
            if reset_at is None and cached.remaining == 0 and cached.reset_at > moment:
                reset_at = cached.reset_at

    if reset_at is None:
        reset_at = moment + _FALLBACK_RESET_SECONDS

    record_rate_limit(
        RateLimit(
            resource=resource,
            limit=limit if limit is not None else 0,
            remaining=0,
            reset_at=reset_at,
            updated_at=moment,
        ),
    )
    detail = stderr.strip() or body.strip()
    return RateLimitError(resource, reset_at, remaining=0, limit=limit, detail=detail)


def check_preflight_limit(resource: str, now: float | None = None) -> None:
    moment = _now(now)
    limit = cached_rate_limit(resource)
    if (
        limit is not None
        and limit.remaining == 0
        and moment < limit.reset_at
        and limit.updated_at <= moment + _CLOCK_SKEW_SECONDS
    ):
        raise RateLimitError(resource, limit.reset_at, remaining=0, limit=limit.limit)


def _record_header_rate_limit(headers: dict[str, str], moment: float, *, default_resource: str) -> None:
    parsed = rate_limit_from_headers(headers, moment, default_resource=default_resource)
    if parsed is not None:
        record_rate_limit(parsed)


def _raise_if_rate_limited(
    status: int | None,
    headers: dict[str, str],
    stderr: str,
    body: str,
    *,
    default_resource: str,
    now: float | None,
) -> None:
    if is_rate_limit_response(status, headers, stderr, body):
        raise resolve_rate_limit_error(
            status,
            headers,
            stderr,
            body,
            default_resource=default_resource,
            now=now,
        )


def _check_response_error(
    result: subprocess.CompletedProcess[str],
    status: int | None,
    headers: dict[str, str],
    body: str,
    *,
    default_resource: str,
    moment: float,
    fallback_message: str,
) -> None:
    if result.returncode == 0:
        return
    stderr = result.stderr or ""
    _raise_if_rate_limited(status, headers, stderr, body, default_resource=default_resource, now=moment)
    _record_header_rate_limit(headers, moment, default_resource=default_resource)
    raise RuntimeError(stderr.strip() or fallback_message)


def rest_get(
    path: str,
    *,
    ttl: float = 0.0,
    timeout: float = 60.0,
    now: float | None = None,
) -> Any:
    moment = _now(now)
    key = f"rest:{path}"
    entry = read_cache(key, ttl=ttl, now=moment)
    if entry is not None and entry.fresh:
        return entry.body

    check_preflight_limit("core", now=moment)

    cmd = ["gh", "api", "-i"]
    if entry is not None and entry.etag:
        cmd += ["-H", f"If-None-Match: {entry.etag}"]
    cmd.append(path)

    def _attempt(attempt_timeout: float) -> tuple[subprocess.CompletedProcess[str], int | None, dict[str, str], str]:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=attempt_timeout, check=False)
        return proc, *parse_http_response(proc.stdout or "")

    result, status, headers, body = retry_transient(
        _attempt,
        timeout=timeout,
        max_attempts=_REST_MAX_ATTEMPTS,
        attempt_timeout=_REST_ATTEMPT_TIMEOUT,
        should_retry_result=lambda item: (
            item[0].returncode != 0 and item[1] is None and is_transient_transport_error(item[0].stderr or "")
        ),
    )
    if entry is not None and (status == 304 or (entry.etag is not None and "HTTP 304" in (result.stderr or ""))):
        _record_header_rate_limit(headers, moment, default_resource="core")
        write_cache(key, entry.body, etag=headers.get("etag") or entry.etag, now=moment)
        return entry.body

    _check_response_error(
        result,
        status,
        headers,
        body,
        default_resource="core",
        moment=moment,
        fallback_message=f"gh api {path} failed",
    )
    _record_header_rate_limit(headers, moment, default_resource="core")
    data = json.loads(body)
    write_cache(key, data, etag=headers.get("etag"), now=moment)
    return data


def cached_graphql(
    key: str,
    fetch: Callable[[], subprocess.CompletedProcess[str]],
    *,
    ttl: float = 0.0,
    now: float | None = None,
    validate: Callable[[Any], None] | None = None,
) -> Any:
    moment = _now(now)
    cache_key = f"graphql:{key}"
    entry = read_cache(cache_key, ttl=ttl, now=moment)
    if entry is not None and entry.fresh:
        return entry.body

    check_preflight_limit("graphql", now=moment)

    response = fetch()
    status, headers, body = parse_http_response(response.stdout or "")
    _check_response_error(
        response,
        status,
        headers,
        body,
        default_resource="graphql",
        moment=moment,
        fallback_message=f"gh api graphql {key} failed",
    )

    data = json.loads(body)
    pages = data if isinstance(data, list) else [data]
    for page in pages:
        if not isinstance(page, dict) or not page.get("errors"):
            continue
        errors = page["errors"]
        error_items = errors if isinstance(errors, list) else [errors]
        for err in error_items:
            err_type = str(err.get("type", "")).upper() if isinstance(err, dict) else ""
            err_msg = str(err.get("message", "")).lower() if isinstance(err, dict) else str(err).lower()
            if err_type == "RATE_LIMITED" or "rate limit" in err_msg:
                raise resolve_rate_limit_error(
                    status,
                    headers,
                    response.stderr or "",
                    json.dumps(errors, ensure_ascii=False),
                    default_resource="graphql",
                    now=moment,
                )
        _record_header_rate_limit(headers, moment, default_resource="graphql")
        raise RuntimeError(f"GraphQL query {key} failed: {errors}")

    _record_header_rate_limit(headers, moment, default_resource="graphql")
    last_data = pages[-1].get("data") if pages and isinstance(pages[-1], dict) else None
    if isinstance(last_data, dict):
        gql_limit = _rate_limit_from_graphql(last_data.get("rateLimit"), moment)
        if gql_limit is not None:
            record_rate_limit(gql_limit)

    if validate is not None:
        validate(data)
    write_cache(cache_key, data, now=moment)
    return data


def check_cli_rate_limit(
    result: subprocess.CompletedProcess[str],
    *,
    default_resource: str = "core",
    now: float | None = None,
) -> None:
    status, headers, body = parse_http_response(result.stdout or "")
    _raise_if_rate_limited(
        status,
        headers,
        result.stderr or "",
        body,
        default_resource=default_resource,
        now=now,
    )
