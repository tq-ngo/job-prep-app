import asyncio
import inspect
import random
import logging
from typing import Any, Awaitable, Callable, Dict, Iterable, Optional
from urllib.parse import urlparse, urljoin
from curl_cffi import CurlOpt, requests

from app.core.url_guard import CrawlTarget, UnsafeUrlError, resolve_crawl_target
from app.scraping.circuit_breaker import circuit_breaker

logger = logging.getLogger(__name__)

# Cap scraped HTTP response bodies at 5 MB to prevent worker OOM / decompression bombs.
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
_SENSITIVE_REDIRECT_HEADERS = {"cookie", "authorization"}
_RETRYABLE_STATUSES = {403, 429, 500, 502, 503, 504}


def _strip_sensitive_headers(headers: Dict[str, str]) -> Dict[str, str]:
    return {
        k: v for k, v in headers.items() if k.lower() not in _SENSITIVE_REDIRECT_HEADERS
    }


class TLSImpersonateScraper:
    """
    HTTP Engine using curl_cffi to bypass JA3/JA4 TLS fingerprinting checks.
    Impersonates real Chrome browser handshakes at the C layer.
    """
    def __init__(
        self,
        proxy_url: Optional[str] = None,
        proxy_urls: Optional[list[str]] = None,
        *,
        transport: Optional[Callable[..., Any]] = None,
        resolver: Optional[Callable[[str], Iterable[Any]]] = None,
        circuit_breaker: Any = None,
        sleep_fn: Optional[Callable[[float], Awaitable[None]]] = None,
    ):
        pool: list[str] = []
        for candidate in ([proxy_url] if proxy_url else []) + list(proxy_urls or []):
            cleaned = (candidate or "").strip()
            if cleaned and cleaned not in pool:
                pool.append(cleaned)
        self.proxy_urls = pool
        self.proxy_url = pool[0] if pool else None
        self._proxy_index = 0
        self._transport = transport
        self._resolver = resolver
        self._circuit_breaker = circuit_breaker
        self._sleep_fn = sleep_fn
        self.default_headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Sec-Ch-Ua": '"Not_A Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"',
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"macOS"',
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
            "Upgrade-Insecure-Requests": "1",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        }

    def _next_proxy(self) -> Optional[str]:
        if not self.proxy_urls:
            return None
        selected = self.proxy_urls[self._proxy_index % len(self.proxy_urls)]
        self._proxy_index = (self._proxy_index + 1) % len(self.proxy_urls)
        return selected

    async def fetch_page(
        self,
        url: str,
        max_retries: int = 3,
        base_backoff: float = 2.0,
        headers: Optional[Dict[str, str]] = None,
        max_redirects: int = 5,
        proxy_url: Optional[str] = None,
    ) -> Optional[str]:
        """
        Fetches a target URL with TLS impersonation, automatic retries,
        exponential backoff, randomized jitter, SSRF DNS pinning, cross-host
        credential stripping, and response-size caps.
        """
        base_headers = {**self.default_headers, **(headers or {})}
        cb = self._circuit_breaker if self._circuit_breaker is not None else circuit_breaker
        transport = self._transport if self._transport is not None else requests.get
        sleep = self._sleep_fn if self._sleep_fn is not None else asyncio.sleep

        def _resolve_target(target_url: str) -> CrawlTarget:
            if self._resolver is not None:
                return resolve_crawl_target(target_url, resolver=self._resolver)
            return resolve_crawl_target(target_url)

        try:
            target = await asyncio.to_thread(_resolve_target, url)
        except UnsafeUrlError as exc:
            logger.error("Refusing to fetch unsafe URL %s: %s", url, exc)
            return None

        admitted: set = set()

        async def _admit(domain: str) -> bool:
            if domain in admitted:
                return True
            if not await cb.allow_request(domain):
                logger.warning("Circuit breaker OPEN for %s — skipping fetch", domain)
                return False
            admitted.add(domain)
            return True

        failed_domain: Optional[str] = None

        for attempt in range(1, max_retries + 1):
            hop: CrawlTarget = target
            domain = urlparse(hop.url).netloc.lower()
            hop_headers = dict(base_headers)
            attempt_proxy = proxy_url if proxy_url is not None else self._next_proxy()
            proxies = {"http": attempt_proxy, "https": attempt_proxy} if attempt_proxy else None
            if not await _admit(domain):
                return None

            try:
                redirect_count = 0
                while True:
                    pin = hop.curl_resolve() if not proxies else []
                    curl_opts = {CurlOpt.RESOLVE: pin} if pin else None
                    if inspect.iscoroutinefunction(transport):
                        response = await transport(
                            hop.url,
                            headers=hop_headers,
                            impersonate="chrome120",
                            proxies=proxies,
                            timeout=15,
                            allow_redirects=False,
                            curl_options=curl_opts,
                        )
                    else:
                        response = await asyncio.to_thread(
                            transport,
                            hop.url,
                            headers=hop_headers,
                            impersonate="chrome120",
                            proxies=proxies,
                            timeout=15,
                            allow_redirects=False,
                            curl_options=curl_opts,
                        )

                    # Handle 3xx redirects manually to validate destination against SSRF guard
                    if response.status_code in (301, 302, 303, 307, 308):
                        loc = response.headers.get("location") or response.headers.get("Location")
                        if not loc:
                            logger.error("Redirect without Location from %s", hop.url)
                            return None
                        next_url = urljoin(hop.url, loc)
                        prev_host = hop.host
                        try:
                            hop = await asyncio.to_thread(_resolve_target, next_url)
                        except UnsafeUrlError as ssrf_err:
                            logger.error(
                                "Redirect to unsafe URL blocked (%s -> %s): %s",
                                url, next_url, ssrf_err,
                            )
                            return None

                        # Never leak Cookie or Authorization headers across origins.
                        if hop.host != prev_host:
                            hop_headers = _strip_sensitive_headers(hop_headers)

                        redirect_count += 1
                        if redirect_count > max_redirects:
                            logger.warning("Too many redirects (> %d) for %s", max_redirects, url)
                            return None

                        domain = urlparse(hop.url).netloc.lower()
                        if not await _admit(domain):
                            return None
                        continue

                    if response.status_code == 200:
                        content_len = response.headers.get("content-length") or response.headers.get("Content-Length")
                        if content_len and content_len.isdigit() and int(content_len) > MAX_RESPONSE_BYTES:
                            logger.warning("Refusing oversized response (%s bytes) from %s", content_len, hop.url)
                            return None
                        text = response.text
                        if text and len(text.encode("utf-8", errors="ignore")) > MAX_RESPONSE_BYTES:
                            logger.warning("Response body exceeded %d bytes from %s", MAX_RESPONSE_BYTES, hop.url)
                            return None
                        await cb.record_success(domain)
                        return text
                    elif response.status_code in _RETRYABLE_STATUSES:
                        failed_domain = domain
                        logger.warning(
                            "Attempt %d/%d: Encountered status %d for %s. Backing off.",
                            attempt, max_retries, response.status_code, hop.url,
                        )
                        break
                    else:
                        logger.error("Unrecoverable HTTP status %d for URL: %s", response.status_code, hop.url)
                        return None

            except Exception as exc:
                failed_domain = domain
                logger.error("Attempt %d/%d failed for %s with error: %s", attempt, max_retries, hop.url, exc)

            if attempt < max_retries:
                jitter = random.uniform(0.5, 1.5)
                backoff_delay = (base_backoff * (2 ** (attempt - 1))) + jitter
                await sleep(backoff_delay)

        if failed_domain:
            await cb.record_failure(failed_domain)
        logger.error("Failed to fetch %s after %d retries.", url, max_retries)
        return None


http_scraper = TLSImpersonateScraper()
