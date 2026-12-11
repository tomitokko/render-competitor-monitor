"""Fetch a public web page and turn it into comparable plain text."""

import hashlib
import ipaddress
import os
import re
import socket
from urllib import robotparser
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

USER_AGENT = "CompetitorMonitorDemo/1.0"
MAX_CHARS = 20_000
MAX_REDIRECTS = 5


class SkipPage(Exception):
    """A page we should not fetch or retry (blocked, not public, 4xx)."""


def _is_public_host(host: str) -> bool:
    """Only fetch hosts that resolve to public IPs (no private network, no localhost)."""
    if os.environ.get("ALLOW_PRIVATE_URLS") == "true":  # local development only
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            return False
    return True


def _get(url: str, timeout: float = 20.0) -> httpx.Response:
    """GET with redirects followed by hand, so every hop is checked."""
    for _ in range(MAX_REDIRECTS + 1):
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise SkipPage(f"Not an http(s) URL: {url}")
        if not _is_public_host(parsed.hostname):
            raise SkipPage(f"{parsed.hostname} is not a public host")
        response = httpx.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
        if response.is_redirect and "location" in response.headers:
            url = urljoin(url, response.headers["location"])
            continue
        return response
    raise SkipPage(f"Too many redirects for {url}")


def is_allowed(url: str) -> bool:
    """Respect robots.txt for our user agent."""
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    try:
        response = _get(robots_url, timeout=10.0)
    except httpx.HTTPError:
        return True  # robots.txt unreachable: treat as allowed
    if response.status_code in (401, 403):
        return False
    if response.status_code >= 400:
        return True  # no robots.txt
    parser = robotparser.RobotFileParser()
    parser.parse(response.text.splitlines())
    return parser.can_fetch(USER_AGENT, url)


def fetch_text(url: str) -> str:
    """Download a page and return its visible text, one line per block."""
    response = _get(url)
    if 400 <= response.status_code < 500:
        raise SkipPage(f"{url} returned HTTP {response.status_code}")
    response.raise_for_status()  # 5xx raises, so Render retries the task

    soup = BeautifulSoup(response.text, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "template", "head"]):
        tag.decompose()
    lines = (re.sub(r"\s+", " ", line).strip() for line in soup.get_text("\n").splitlines())
    return "\n".join(line for line in lines if line)[:MAX_CHARS]


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()
