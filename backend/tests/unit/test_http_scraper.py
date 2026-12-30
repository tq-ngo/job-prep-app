"""
TLSImpersonateScraper redirect handling, SSRF checks, retries, and circuit breaker
integration tested via injected transport, DNS resolver, circuit breaker, and sleep seams.
"""
import ipaddress
from dataclasses import dataclass, field

import pytest
from curl_cffi import CurlOpt

from app.scraping import jd_extractor
from app.scraping.circuit_breaker import CircuitBreaker, CircuitState, FAILURE_THRESHOLD
from app.scraping.http_scraper import TLSImpersonateScraper

PUBLIC = ipaddress.ip_address("93.184.216.34")
PRIVATE = ipaddress.ip_address("10.0.0.7")


@dataclass
class FakeResponse:
    status_code: int
    text: str = ""
    headers: dict = field(default_factory=dict)


class FakeTransport:
    def __init__(self, responses: list[FakeResponse]):
        self._responses = list(responses)
        self.calls: list[dict] = []

    def __call__(self, url: str, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if len(self._responses) == 1:
            return self._responses[0]
        return self._responses.pop(0)


class RecordingBreaker:
    def __init__(self, *, allow: bool = True):
        self.allow = allow
        self.allowed: list[str] = []
        self.successes: list[str] = []
        self.failures: list[str] = []

    async def allow_request(self, domain: str) -> bool:
        self.allowed.append(domain)
        return self.allow

    async def record_success(self, domain: str) -> None:
        self.successes.append(domain)

    async def record_failure(self, domain: str) -> None:
        self.failures.append(domain)


def _resolver(mapping: dict):
    def resolve(host: str):
        return [mapping[host]]

    return resolve


@pytest.mark.unit
async def test_follows_safe_redirect_and_pins_each_hop():
    transport = FakeTransport(
        [
            FakeResponse(302, headers={"location": "https://jobs.example.org/posting/1"}),
            FakeResponse(200, text="<html>JD</html>"),
        ]
    )
    breaker = RecordingBreaker()
    scraper = TLSImpersonateScraper(
        transport=transport,
        resolver=_resolver({"example.com": PUBLIC, "jobs.example.org": PUBLIC}),
        circuit_breaker=breaker,
    )

    text = await scraper.fetch_page("https://example.com/apply")

    assert text == "<html>JD</html>"
    pins = [call["curl_options"][CurlOpt.RESOLVE] for call in transport.calls]
    assert pins == [
        ["example.com:443:93.184.216.34"],
        ["jobs.example.org:443:93.184.216.34"],
    ]
    assert breaker.successes == ["jobs.example.org"]


@pytest.mark.unit
async def test_blocks_redirect_to_private_address():
    transport = FakeTransport(
        [FakeResponse(302, headers={"location": "http://internal.example.com/admin"})]
    )
    scraper = TLSImpersonateScraper(
        transport=transport,
        resolver=_resolver({"example.com": PUBLIC, "internal.example.com": PRIVATE}),
        circuit_breaker=RecordingBreaker(),
    )

    text = await scraper.fetch_page("https://example.com/apply")

    assert text is None
    assert len(transport.calls) == 1  # the private hop is never requested


@pytest.mark.unit
async def test_redirect_without_location_is_terminal():
    transport = FakeTransport([FakeResponse(302)])
    scraper = TLSImpersonateScraper(
        transport=transport,
        resolver=lambda _host: [PUBLIC],
        circuit_breaker=RecordingBreaker(),
    )

    text = await scraper.fetch_page("https://example.com/x")

    assert text is None
    assert len(transport.calls) == 1  # not retried


@pytest.mark.unit
async def test_strips_sensitive_headers_on_cross_host_redirect():
    transport = FakeTransport(
        [
            FakeResponse(302, headers={"location": "https://other.org/next"}),
            FakeResponse(200, text="ok"),
        ]
    )
    scraper = TLSImpersonateScraper(
        transport=transport,
        resolver=lambda _host: [PUBLIC],
        circuit_breaker=RecordingBreaker(),
    )

    text = await scraper.fetch_page(
        "https://linkedin.com/jobs",
        headers={"Cookie": "li_at=SECRET", "Authorization": "Bearer secret"},
    )

    assert text == "ok"
    assert "Cookie" in transport.calls[0]["headers"]
    assert "Authorization" in transport.calls[0]["headers"]
    assert "Cookie" not in transport.calls[1]["headers"]
    assert "Authorization" not in transport.calls[1]["headers"]


@pytest.mark.unit
async def test_proxy_disables_pinning():
    transport = FakeTransport([FakeResponse(200, text="ok")])
    scraper = TLSImpersonateScraper(
        proxy_url="http://proxy:3128",
        transport=transport,
        resolver=lambda _host: [PUBLIC],
        circuit_breaker=RecordingBreaker(),
    )

    text = await scraper.fetch_page("https://example.com/x")

    assert text == "ok"
    assert transport.calls[0]["curl_options"] is None


@pytest.mark.unit
async def test_retries_charge_breaker_once_and_use_injected_sleep(fake_redis):
    transport = FakeTransport([FakeResponse(429)])
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    cb = CircuitBreaker(redis=fake_redis)
    scraper = TLSImpersonateScraper(
        transport=transport,
        resolver=lambda _host: [PUBLIC],
        circuit_breaker=cb,
        sleep_fn=fake_sleep,
    )

    text = await scraper.fetch_page("https://example.com/x", max_retries=3)

    assert text is None
    assert len(transport.calls) == 3
    assert len(sleeps) == 2
    status = await cb.get_status("example.com")
    assert status.failure_count == 1
    assert status.state == CircuitState.CLOSED
    assert FAILURE_THRESHOLD > 1


@pytest.mark.unit
def test_passthrough_wrappers_removed():
    assert not hasattr(TLSImpersonateScraper, "fetch")
    assert not hasattr(jd_extractor, "fetch_jd")
