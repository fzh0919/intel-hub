"""SSRF-hardened HTTP transport, redirect handling, and bounded body reads (L2)."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from collections.abc import AsyncIterator, Iterable
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

from src.collectors.base import (
    CollectorRateLimitError,
    FetchError,
    SSRFError,
    parse_retry_after,
)

ALLOWED_PORTS = frozenset({80, 443})
ALLOWED_MIMES = frozenset({
    "text/html",
    "application/xhtml+xml",
    "text/plain",
    "application/xml",
    "text/xml",
    "application/rss+xml",
    "application/atom+xml",
})
MAX_HTML_BYTES = 2 * 1024 * 1024  # 2 MiB hard stream cap
MAX_REDIRECTS = 3
DEFAULT_TIMEOUT_SEC = 15.0
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_DEFAULT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_SENSITIVE_REDIRECT_HEADERS = frozenset({"authorization", "cookie"})


def _ensure_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address, host: str) -> str:
    """Validate that an IP (unwrapping IPv4-mapped IPv6) is globally routable."""
    target = ip_obj.ipv4_mapped if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped else ip_obj
    if not target.is_global or target in _CGNAT_NET or target.is_multicast or target.is_unspecified:
        raise SSRFError(f"Blocked non-public IP {target} resolved for host '{host}'")
    return str(ip_obj)


def validate_public_url(raw_url: str) -> str:
    """Validate scheme, absence of userinfo, port, and obvious internal hosts before connect."""
    cleaned = raw_url.strip()
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise SSRFError(f"Forbidden URL scheme: '{parsed.scheme}'")
    if parsed.username is not None or parsed.password is not None:
        raise SSRFError("URLs containing userinfo credentials are forbidden")
    host = (parsed.hostname or "").strip().rstrip(".")
    if not host:
        raise SSRFError("URL must include a hostname")

    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    if port not in ALLOWED_PORTS:
        raise SSRFError(f"Forbidden port {port}; only 80/443 allowed")

    try:
        ip_obj = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        if "." not in host:
            raise SSRFError(f"Single-label internal host '{host}' is forbidden") from None
        return cleaned

    _ensure_public_ip(ip_obj, host)
    return cleaned


def _origin_of(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return scheme, (parsed.hostname or "").lower(), port


class SafeNetworkBackend(httpcore.AsyncNetworkBackend):
    """httpcore network backend that pins DNS resolution and blocks private/CGNAT IPs."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._inner = inner or httpcore.AsyncNetworkBackend()
        if type(self._inner) is httpcore.AsyncNetworkBackend:
            from httpcore._backends.auto import AutoBackend

            self._inner = AutoBackend()

    async def resolve_and_validate(self, host: str, port: int) -> list[str]:
        """Resolve host via getaddrinfo, reject any non-global IP, prefer IPv4 order."""
        if port not in ALLOWED_PORTS:
            raise SSRFError(f"Forbidden port {port}")
        cleaned = host.strip().strip("[]").rstrip(".")
        if not cleaned:
            raise SSRFError("Empty target host")

        try:
            ip_obj = ipaddress.ip_address(cleaned)
            return [_ensure_public_ip(ip_obj, host)]
        except ValueError:
            if "." not in cleaned:
                raise SSRFError(f"Single-label internal host '{host}' is forbidden") from None

        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(cleaned, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise httpcore.ConnectError(f"DNS lookup failed for '{host}': {exc}") from exc
        if not infos:
            raise FetchError(f"DNS resolution returned no addresses for '{host}'")

        v4_ips: list[str] = []
        v6_ips: list[str] = []
        for family, _, _, _, sockaddr in infos:
            ip_str = str(sockaddr[0]).split("%", 1)[0]
            ip_obj = ipaddress.ip_address(ip_str)
            validated = _ensure_public_ip(ip_obj, host)
            bucket = v4_ips if family == socket.AF_INET else v6_ips
            if validated not in bucket:
                bucket.append(validated)
        return [*v4_ips, *v6_ips]

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        ips = await self.resolve_and_validate(host, port)
        candidates = ips[:3]
        if not candidates:
            raise FetchError(f"DNS resolution returned no usable addresses for '{host}'")
        deadline = time.monotonic() + float(timeout) if timeout is not None else None
        last_exc: BaseException | None = None
        for idx, ip in enumerate(candidates):
            per_try: float | None = None
            if deadline is not None and timeout is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                per_try = (
                    remaining
                    if idx == len(candidates) - 1
                    else min(remaining, max(float(timeout) / len(candidates), 2.0))
                )
            try:
                return await self._inner.connect_tcp(
                    ip,
                    port,
                    timeout=per_try,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc
        raise httpcore.ConnectTimeout(f"Connect deadline exhausted for '{host}'")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise SSRFError("Unix domain sockets are forbidden")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


_HTTPCORE_EXC_MAP: tuple[tuple[type[BaseException], type[httpx.HTTPError]], ...] = (
    (httpcore.ConnectTimeout, httpx.ConnectTimeout),
    (httpcore.ReadTimeout, httpx.ReadTimeout),
    (httpcore.WriteTimeout, httpx.WriteTimeout),
    (httpcore.PoolTimeout, httpx.PoolTimeout),
    (httpcore.ConnectError, httpx.ConnectError),
    (httpcore.ReadError, httpx.ReadError),
    (httpcore.WriteError, httpx.WriteError),
    (httpcore.RemoteProtocolError, httpx.RemoteProtocolError),
    (httpcore.LocalProtocolError, httpx.LocalProtocolError),
    (httpcore.UnsupportedProtocol, httpx.UnsupportedProtocol),
    (httpcore.ProxyError, httpx.ProxyError),
    (httpcore.NetworkError, httpx.NetworkError),
    (httpcore.TimeoutException, httpx.TimeoutException),
    (httpcore.ProtocolError, httpx.ProtocolError),
)


def _map_httpcore_exception(exc: BaseException) -> httpx.HTTPError | None:
    """Translate an httpcore transport exception into the matching public httpx exception."""
    for core_cls, httpx_cls in _HTTPCORE_EXC_MAP:
        if isinstance(exc, core_cls):
            return httpx_cls(str(exc))
    return None


class _SafeAsyncResponseStream(httpx.AsyncByteStream):
    """Public httpx AsyncByteStream wrapper around an httpcore response stream."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._stream:
                yield chunk
        except (httpcore.TimeoutException, httpcore.NetworkError, httpcore.ProtocolError, httpcore.ProxyError) as exc:
            mapped = _map_httpcore_exception(exc)
            if mapped is None:
                raise
            raise mapped from exc

    async def aclose(self) -> None:
        if hasattr(self._stream, "aclose"):
            await self._stream.aclose()


class SafeAsyncHTTPTransport(httpx.AsyncBaseTransport):
    """Public httpx transport backed by httpcore.AsyncConnectionPool + SafeNetworkBackend."""

    def __init__(
        self,
        *,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
        max_connections: int = 10,
        max_keepalive_connections: int = 5,
    ) -> None:
        self.network_backend = network_backend or SafeNetworkBackend()
        self._pool = httpcore.AsyncConnectionPool(
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            network_backend=self.network_backend,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        try:
            resp = await self._pool.handle_async_request(req)
        except (httpcore.TimeoutException, httpcore.NetworkError, httpcore.ProtocolError, httpcore.ProxyError) as exc:
            mapped = _map_httpcore_exception(exc)
            if mapped is None:
                raise
            raise mapped from exc
        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=_SafeAsyncResponseStream(resp.stream),
            extensions=resp.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


def build_safe_http_client(
    *,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    headers: dict[str, str] | None = None,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
) -> httpx.AsyncClient:
    """Create an httpx.AsyncClient wired to SafeAsyncHTTPTransport with redirects disabled."""
    transport = SafeAsyncHTTPTransport(network_backend=network_backend)
    merged_headers = {"User-Agent": _DEFAULT_UA}
    if headers:
        merged_headers.update(headers)
    return httpx.AsyncClient(
        transport=transport,
        follow_redirects=False,
        timeout=httpx.Timeout(timeout_sec),
        headers=merged_headers,
    )


async def _read_bounded_stream(response: httpx.Response, max_bytes: int, url: str) -> bytes:
    content_len = response.headers.get("content-length")
    if content_len and content_len.strip().isdigit() and int(content_len.strip()) > max_bytes:
        raise FetchError(f"Response Content-Length exceeds {max_bytes} bytes for {url}")
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise FetchError(f"Response body exceeded {max_bytes} byte cap for {url}")
        chunks.append(chunk)
    return b"".join(chunks)


async def safe_get_with_redirects(
    client: httpx.AsyncClient,
    raw_url: str,
    *,
    max_bytes: int = MAX_HTML_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    allowed_mimes: frozenset[str] = ALLOWED_MIMES,
    headers: dict[str, str] | None = None,
) -> tuple[str, int, str, bytes, httpx.Headers]:
    """Perform bounded GET with manual SSRF-validated redirect hops."""
    current_url = validate_public_url(raw_url)
    hop_headers = dict(headers) if headers else None
    for _ in range(max_redirects + 1):
        async with client.stream("GET", current_url, headers=hop_headers) as resp:
            if resp.status_code in {301, 302, 303, 307, 308}:
                loc = resp.headers.get("location")
                if not loc:
                    raise FetchError(f"Redirect {resp.status_code} missing Location at {current_url}")
                next_url = validate_public_url(urljoin(current_url, loc))
                if hop_headers is not None and _origin_of(current_url) != _origin_of(next_url):
                    hop_headers = {
                        key: value
                        for key, value in hop_headers.items()
                        if key.lower() not in _SENSITIVE_REDIRECT_HEADERS
                    }
                current_url = next_url
                continue

            if resp.status_code == 304:
                return current_url, 304, "", b"", resp.headers
            if resp.status_code == 429:
                ra = parse_retry_after(resp.headers.get("retry-after"))
                raise CollectorRateLimitError(
                    f"HTTP 429 from {current_url}", status_code=429, retry_after_sec=ra
                )
            if resp.status_code in {404, 410}:
                raise FetchError(f"HTTP {resp.status_code} from {current_url}", status_code=resp.status_code, permanent=True)
            if resp.status_code >= 400:
                ra = parse_retry_after(resp.headers.get("retry-after"))
                raise FetchError(f"HTTP {resp.status_code} from {current_url}", status_code=resp.status_code, retry_after_sec=ra)

            mime = resp.headers.get("content-type", "text/html").split(";", 1)[0].strip().lower()
            if mime and mime not in allowed_mimes:
                raise FetchError(f"Unsupported Content-Type '{mime}' at {current_url}")

            body = await _read_bounded_stream(resp, max_bytes, current_url)
            return current_url, resp.status_code, mime, body, resp.headers

    raise FetchError(f"Exceeded max redirects ({max_redirects}) for {raw_url}")
