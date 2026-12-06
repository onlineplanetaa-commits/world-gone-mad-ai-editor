"""Multi-channel article discovery, caching, rate-limiting, deduplication, and ranking engine."""

from __future__ import annotations

import gzip
import html
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from html.parser import HTMLParser
from typing import Any, Optional
from urllib.parse import parse_qsl, quote_plus, urlencode, urljoin, urlparse, urlunparse

try:
    import requests as _requests  # type: ignore
except ImportError:  # pragma: no cover - stdlib fallback when requests is absent
    _requests = None

try:
    import feedparser as _feedparser  # type: ignore
except ImportError:  # pragma: no cover - stdlib XML fallback when feedparser is absent
    _feedparser = None

try:
    from bs4 import BeautifulSoup as _BeautifulSoup  # type: ignore
except ImportError:  # pragma: no cover - stdlib HTMLParser fallback when bs4 is absent
    _BeautifulSoup = None

from content_filter import (
    TOPIC_KEYWORDS,
    evaluate_topic_relevance,
    extract_embedded_target_url,
    has_commerce_or_noise_signals,
    is_non_article_url,
)
from date_extractor import (
    RANGE_QUERY_HINTS,
    _extract_date_from_snippet,
    extract_date_from_url,
    extract_html_publication_date,
    extract_rss_entry_date,
    format_display_date,
    matches_time_range,
    parse_date_string,
)
from sources_catalog import (
    EXCLUDED_ROOT_DOMAINS,
    get_sources_for_ui_topic,
    is_excluded_domain,
    is_user_excluded_site,
    normalize_domain,
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/rss+xml;q=0.8,*/*;q=0.7",
    "Accept-Language": "en-US,en;q=0.9",
}

_TRACKING_QUERY_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "fbclid", "gclid", "mc_cid", "mc_eid", "ref", "source",
    "ocid", "cmpid", "ncid", "ito", "sr_share", "ipid",
}

_SSL_CONTEXT = ssl.create_default_context()
_VISITED_LOCK = threading.Lock()
_THREAD_LOCAL = threading.local()


class RunTelemetry:
    """Thread-safe per-search diagnostics and per-domain dead-host short-circuit tracker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.feeds_attempted = 0
        self.feeds_succeeded = 0
        self.feeds_failed = 0
        self.sections_attempted = 0
        self.sections_succeeded = 0
        self.sections_failed = 0
        self.sitemaps_attempted = 0
        self.sitemaps_succeeded = 0
        self.raw_items_scanned = 0
        self.rss_results_accepted = 0
        self.section_results_accepted = 0
        self.sitemap_results_accepted = 0
        self.google_queries_attempted = 0
        self.google_queries_succeeded = 0
        self.google_results_raw = 0
        self.google_results_accepted = 0
        self.google_errors = 0
        self.bing_queries_attempted = 0
        self.bing_queries_succeeded = 0
        self.bing_results_raw = 0
        self.bing_results_accepted = 0
        self.bing_errors = 0
        self.timeout_count = 0
        self.error_count = 0
        self.unknown_date_count = 0
        self.duplicate_count = 0
        self.publisher_cap_count = 0
        self.drop_reasons: dict[str, int] = {
            "commerce_or_noise": 0,
            "off_topic": 0,
            "out_of_date_range": 0,
            "unknown_date": 0,
            "ua_stena_blocked": 0,
            "duplicate": 0,
            "publisher_cap": 0,
        }
        self._dead_domains: set[str] = set()

    def is_domain_dead(self, domain: str) -> bool:
        if not domain:
            return False
        with self._lock:
            return domain in self._dead_domains

    def mark_domain_dead(self, domain: str) -> None:
        if not domain:
            return
        with self._lock:
            self._dead_domains.add(domain)

    def inc(self, attr: str, amount: int = 1) -> None:
        with self._lock:
            setattr(self, attr, getattr(self, attr, 0) + amount)

    def inc_drop(self, bucket: str, amount: int = 1) -> None:
        with self._lock:
            self.drop_reasons[bucket] = self.drop_reasons.get(bucket, 0) + amount
            if bucket == "unknown_date":
                self.unknown_date_count += amount
            elif bucket == "duplicate":
                self.duplicate_count += amount
            elif bucket == "publisher_cap":
                self.publisher_cap_count += amount

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "feeds_attempted": self.feeds_attempted,
                "feeds_succeeded": self.feeds_succeeded,
                "feeds_failed": self.feeds_failed,
                "sections_attempted": self.sections_attempted,
                "sections_succeeded": self.sections_succeeded,
                "sections_failed": self.sections_failed,
                "sitemaps_attempted": self.sitemaps_attempted,
                "sitemaps_succeeded": self.sitemaps_succeeded,
                "raw_items_scanned": self.raw_items_scanned,
                "rss_results_accepted": self.rss_results_accepted,
                "section_results_accepted": self.section_results_accepted,
                "sitemap_results_accepted": self.sitemap_results_accepted,
                "google_queries_attempted": self.google_queries_attempted,
                "google_queries_succeeded": self.google_queries_succeeded,
                "google_results_raw": self.google_results_raw,
                "google_results_accepted": self.google_results_accepted,
                "google_errors": self.google_errors,
                "bing_queries_attempted": self.bing_queries_attempted,
                "bing_queries_succeeded": self.bing_queries_succeeded,
                "bing_results_raw": self.bing_results_raw,
                "bing_results_accepted": self.bing_results_accepted,
                "bing_errors": self.bing_errors,
                "timeout_count": self.timeout_count,
                "error_count": self.error_count,
                "unknown_date_count": self.unknown_date_count,
                "duplicate_count": self.duplicate_count,
                "drop_reasons": dict(self.drop_reasons),
            }


# ---------------------------------------------------------------------------
# Thread-safe TTL response cache & per-domain rate limiter
# ---------------------------------------------------------------------------
class ResponseCache:
    """In-memory TTL cache for fetched feeds, section pages, and sitemaps."""

    def __init__(self, ttl_seconds: int = 600, max_entries: int = 800):
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._store: dict[str, tuple[float, tuple[int, str, str, bytes]]] = {}

    def get(self, url: str) -> Optional[tuple[int, str, str, bytes]]:
        now = time.monotonic()
        with self._lock:
            item = self._store.get(url)
            if not item:
                return None
            expires_at, value = item
            if now > expires_at:
                del self._store[url]
                return None
            return value

    def set(self, url: str, value: tuple[int, str, str, bytes]) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._store) >= self.max_entries:
                # Evict oldest 20%
                oldest = sorted(self._store.items(), key=lambda kv: kv[1][0])[: max(1, self.max_entries // 5)]
                for k, _ in oldest:
                    self._store.pop(k, None)
            self._store[url] = (now + self.ttl_seconds, value)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


GLOBAL_CACHE = ResponseCache(ttl_seconds=600, max_entries=400)


class DomainRateLimiter:
    """Per-domain request cap & minimum spacing within a single discovery run."""

    def __init__(self, min_interval: float = 0.25, max_per_domain: int = 8):
        self.min_interval = min_interval
        self.max_per_domain = max_per_domain
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}
        self._last_ts: dict[str, float] = {}

    def acquire(self, domain: str) -> bool:
        if not domain:
            return False
        wait_needed = 0.0
        with self._lock:
            cnt = self._counts.get(domain, 0)
            if cnt >= self.max_per_domain:
                return False
            now = time.monotonic()
            last = self._last_ts.get(domain, 0.0)
            elapsed = now - last
            if elapsed < self.min_interval:
                wait_needed = self.min_interval - elapsed
            self._counts[domain] = cnt + 1
            self._last_ts[domain] = now + wait_needed
        if wait_needed > 0:
            time.sleep(wait_needed)
        return True


# ---------------------------------------------------------------------------
# URL normalization & safe HTTP fetching
# ---------------------------------------------------------------------------
def normalize_url(url: str) -> str:
    """Normalize URL for deduplication (strip fragments & tracking params)."""
    if not url:
        return ""
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return url.strip()
        host = parsed.hostname.lower()
        path = parsed.path or "/"
        if path != "/" and path.endswith("/"):
            path = path[:-1]
        filtered_qs = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=False)
            if k.lower() not in _TRACKING_QUERY_PARAMS
        ]
        query = urlencode(filtered_qs, doseq=True)
        return urlunparse(("https", host, path, "", query, ""))
    except Exception:
        return url.strip()


def _is_public_host(hostname: str, port: int) -> bool:
    """Block SSRF against loopback, private, link-local, or reserved IP ranges."""
    if not hostname:
        return False
    low = hostname.lower()
    if low in ("localhost",) or low.endswith((".local", ".internal")):
        return False
    try:
        # When an HTTP/HTTPS proxy is configured in the container environment,
        # DNS resolution may be delegated to the proxy. Still block literal private IPs.
        try:
            ip = ipaddress.ip_address(low.strip("[]"))
            return ip.is_global
        except ValueError:
            pass
        addrs = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        if not addrs:
            return False
        for item in addrs:
            ip_str = item[4][0].split("%")[0]
            if not ipaddress.ip_address(ip_str).is_global:
                return False
        return True
    except Exception:
        # If local DNS fails in a proxied environment, allow public-looking domain names
        # (non-literal IPs without local suffixes) so proxy can resolve them.
        return "." in low and not low.endswith((".local", ".internal", ".lan"))


def safe_http_get(
    url: str,
    *,
    timeout: tuple[float, float] = (3.5, 6.0),
    max_bytes: int = 1_500_000,
    cache: Optional[ResponseCache] = GLOBAL_CACHE,
    rate_limiter: Optional[DomainRateLimiter] = None,
    visited: Optional[set[str]] = None,
) -> tuple[int, str, str, bytes]:
    """Safely fetch URL with caching, rate limiting, SSRF checks, and ua-stena.info blocking."""
    if not url or is_excluded_domain(url):
        return 0, url, "", b""

    norm = normalize_url(url)
    if visited is not None:
        with _VISITED_LOCK:
            if norm in visited:
                return 0, url, "", b""
            visited.add(norm)

    if cache is not None:
        cached = cache.get(url)
        if cached is not None:
            return cached

    host = normalize_domain(url)
    if rate_limiter is not None and not rate_limiter.acquire(host):
        return 0, url, "", b""

    req_deadline = time.monotonic() + float(timeout[0]) + float(timeout[1]) + 2.0
    http_getter = None
    if _requests is not None:
        if hasattr(_requests, "Session"):
            sess = getattr(_THREAD_LOCAL, "http_session", None)
            if sess is None:
                sess = _requests.Session()
                _THREAD_LOCAL.http_session = sess
            http_getter = sess.get
        else:
            http_getter = _requests.get

    current_url = url
    for _ in range(5):
        if time.monotonic() >= req_deadline:
            return 0, current_url, "", b""
        parsed = urlparse(current_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return 0, current_url, "", b""
        if is_excluded_domain(current_url):
            return 0, current_url, "", b""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not _is_public_host(parsed.hostname, port):
            return 0, current_url, "", b""

        try:
            if http_getter is not None:
                resp = http_getter(
                    current_url,
                    headers=DEFAULT_HEADERS,
                    timeout=timeout,
                    allow_redirects=False,
                    stream=True,
                )
                if resp.is_redirect or resp.is_permanent_redirect:
                    loc = resp.headers.get("Location", "")
                    resp.close()
                    if not loc:
                        return 0, current_url, "", b""
                    current_url = urljoin(current_url, loc)
                    continue
                status = resp.status_code
                ct = (resp.headers.get("Content-Type") or "").lower()
                chunks, total = [], 0
                try:
                    for chunk in resp.iter_content(16384):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > max_bytes or time.monotonic() >= req_deadline:
                            break
                        chunks.append(chunk)
                finally:
                    resp.close()
                payload = b"".join(chunks)
            else:
                req = urllib.request.Request(current_url, headers=DEFAULT_HEADERS)
                with urllib.request.urlopen(req, timeout=timeout[1], context=_SSL_CONTEXT) as resp:
                    status = resp.status
                    current_url = resp.geturl()
                    if is_excluded_domain(current_url):
                        return 0, current_url, "", b""
                    ct = (resp.headers.get("Content-Type") or "").lower()
                    payload = resp.read(max_bytes)

            if payload[:2] == b"\x1f\x8b":
                try:
                    payload = gzip.decompress(payload)
                except Exception:
                    pass

            result = (status, current_url, ct, payload)
            if 200 <= status < 300 and cache is not None:
                cache.set(url, result)
                if current_url != url:
                    cache.set(current_url, result)
            return result
        except urllib.error.HTTPError as exc:
            return exc.code, current_url, "", b""
        except Exception:
            return 0, current_url, "", b""

    return 0, current_url, "", b""


# ---------------------------------------------------------------------------
# RSS / Atom parsing (feedparser + stdlib XML fallback)
# ---------------------------------------------------------------------------
def _entry_get(entry: Any, key: str, default: Any = None) -> Any:
    """Safely read a field from either a dict, FeedParserDict, or attribute object."""
    if entry is None:
        return default
    if isinstance(entry, dict):
        return entry.get(key, default)
    if hasattr(entry, "get"):
        try:
            return entry.get(key, default)
        except Exception:
            pass
    return getattr(entry, key, default)


def _unwrap_aggregator_link(link: str) -> str:
    """Unwrap Bing News / aggregator redirect links into direct publisher article URLs."""
    if not link:
        return ""
    low = link.lower()
    if "bing.com/news/apiclick" in low or "bing.com/ck/" in low:
        embedded = extract_embedded_target_url(link)
        if embedded:
            return embedded
    return link


def parse_feed_entries(raw_bytes: bytes, feed_url: str = "") -> list[dict[str, Any]]:
    """Parse RSS 2.0 / Atom / RDF bytes into normalized entry dicts."""
    if not raw_bytes:
        return []

    if _feedparser is not None:
        try:
            parsed = _feedparser.parse(raw_bytes)
            raw_entries = _entry_get(parsed, "entries", []) or []
            entries = []
            for e in raw_entries:
                try:
                    src_obj = _entry_get(e, "source", {}) or {}
                    if isinstance(src_obj, str):
                        src_title = src_obj
                        src_href = ""
                    else:
                        src_title = _entry_get(src_obj, "title", "") or _entry_get(e, "news_source", "") or ""
                        src_href = _entry_get(src_obj, "href", "") or _entry_get(src_obj, "url", "") or ""
                    thumb = ""
                    media_thumb = _entry_get(e, "media_thumbnail", None)
                    if isinstance(media_thumb, list) and media_thumb:
                        thumb = _entry_get(media_thumb[0], "url", "") or ""
                    if not thumb:
                        thumb = str(_entry_get(e, "news_image", "") or "")
                    link = str(_entry_get(e, "link", "") or "").strip()
                    if link and feed_url and not link.startswith(("http://", "https://")):
                        link = urljoin(feed_url, link)
                    link = _unwrap_aggregator_link(link)
                    entries.append({
                        "title": _clean_text(str(_entry_get(e, "title", "") or "")),
                        "link": link,
                        "summary": _clean_text(str(_entry_get(e, "summary", "") or _entry_get(e, "description", "") or "")),
                        "published": _entry_get(e, "published") or _entry_get(e, "pubDate") or _entry_get(e, "dc_date") or "",
                        "published_parsed": _entry_get(e, "published_parsed"),
                        "updated": _entry_get(e, "updated") or "",
                        "updated_parsed": _entry_get(e, "updated_parsed"),
                        "source": {"title": _clean_text(str(src_title)), "href": str(src_href)},
                        "thumbnail": str(thumb),
                    })
                except Exception:
                    continue
            if entries:
                return entries
        except Exception:
            pass

    return _stdlib_parse_feed(raw_bytes, feed_url=feed_url)


def _stdlib_parse_feed(raw_bytes: bytes, feed_url: str = "") -> list[dict[str, Any]]:
    """Lightweight stdlib RSS/Atom parser with chunk recovery for truncated/malformed XML."""
    root = None
    try:
        root = ET.fromstring(raw_bytes)
    except Exception:
        # Recover from unescaped '&' or control chars inside RSS XML (e.g. NASA feeds)
        try:
            sanitized = re.sub(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]", b"", raw_bytes)
            sanitized = re.sub(
                rb"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)",
                b"&amp;",
                sanitized,
            )
            root = ET.fromstring(sanitized)
        except Exception:
            root = None

    if root is None:
        return _regex_recover_feed_entries(raw_bytes, feed_url=feed_url)

    entries: list[dict[str, Any]] = []
    # RSS 2.0 / RDF <item>
    for item in root.findall(".//item") + root.findall(".//{http://purl.org/rss/1.0/}item"):
        title = _xml_text(item, ("title", "{http://purl.org/rss/1.0/}title"))
        link = _xml_text(item, ("link", "{http://purl.org/rss/1.0/}link", "guid"))
        summary = _xml_text(item, ("description", "{http://purl.org/rss/1.0/}description", "{http://purl.org/rss/1.0/modules/content/}encoded"))
        pub = _xml_text(item, ("pubDate", "{http://purl.org/dc/elements/1.1/}date", "published"))
        upd = _xml_text(item, ("updated",))
        src_el = item.find("source")
        src_title = (src_el.text or "").strip() if src_el is not None else ""
        src_href = (src_el.attrib.get("url") or src_el.attrib.get("href") or "") if src_el is not None else ""
        thumb = ""
        if not src_title:
            for child in item:
                lname = child.tag.split("}")[-1].lower()
                if lname == "source" and child.text and not src_title:
                    src_title = child.text.strip()
                    src_href = child.attrib.get("url") or child.attrib.get("href") or src_href
                elif lname == "image" and child.text and not thumb:
                    thumb = child.text.strip()
        if link and feed_url and not link.startswith(("http://", "https://")):
            link = urljoin(feed_url, link)
        link = _unwrap_aggregator_link(link.strip())
        entries.append({
            "title": _clean_text(title),
            "link": link,
            "summary": _clean_text(summary),
            "published": pub,
            "published_parsed": None,
            "updated": upd,
            "updated_parsed": None,
            "source": {"title": _clean_text(src_title), "href": src_href},
            "thumbnail": thumb,
        })

    if entries:
        return entries

    # Atom <entry>
    atom_ns = "{http://www.w3.org/2005/Atom}"
    for item in root.findall(f".//{atom_ns}entry") + root.findall(".//entry"):
        title = _xml_text(item, (f"{atom_ns}title", "title"))
        link = ""
        for link_el in item.findall(f"{atom_ns}link") + item.findall("link"):
            rel = (link_el.attrib.get("rel") or "alternate").lower()
            href = link_el.attrib.get("href") or ""
            if href and rel in ("alternate", ""):
                link = href
                break
            if href and not link:
                link = href
        if link and feed_url and not link.startswith(("http://", "https://")):
            link = urljoin(feed_url, link)
        link = _unwrap_aggregator_link(link.strip())
        summary = _xml_text(item, (f"{atom_ns}summary", f"{atom_ns}content", "summary", "content"))
        pub = _xml_text(item, (f"{atom_ns}published", "published", f"{atom_ns}created"))
        upd = _xml_text(item, (f"{atom_ns}updated", "updated"))
        entries.append({
            "title": _clean_text(title),
            "link": link,
            "summary": _clean_text(summary),
            "published": pub,
            "published_parsed": None,
            "updated": upd,
            "updated_parsed": None,
            "source": {"title": "", "href": ""},
            "thumbnail": "",
        })

    return entries


def _regex_recover_feed_entries(raw_bytes: bytes, feed_url: str = "") -> list[dict[str, Any]]:
    """Recover complete <item> or <entry> blocks when full XML fails (e.g. byte-truncated feed)."""
    text = raw_bytes.decode("utf-8", errors="replace")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    entries: list[dict[str, Any]] = []

    def _tag_val(block: str, *names: str) -> str:
        for nm in names:
            m = re.search(rf"<{re.escape(nm)}\b[^>]*>(.*?)</{re.escape(nm)}>", block, re.S | re.I)
            if m:
                val = m.group(1).strip()
                if val.startswith("<![CDATA[") and val.endswith("]]>"):
                    val = val[9:-3].strip()
                return val
        return ""

    for m in re.finditer(r"<item\b[^>]*>(.*?)</item>", text, re.S | re.I):
        blk = m.group(1)
        title = _tag_val(blk, "title")
        link = _tag_val(blk, "link", "guid")
        summary = _tag_val(blk, "description", "content:encoded")
        pub = _tag_val(blk, "pubDate", "dc:date", "published")
        upd = _tag_val(blk, "updated")
        src_title = _tag_val(blk, "News:Source", "source")
        if link and feed_url and not link.startswith(("http://", "https://")):
            link = urljoin(feed_url, link)
        link = _unwrap_aggregator_link(_clean_text(link).strip())
        if title and link:
            entries.append({
                "title": _clean_text(title),
                "link": link,
                "summary": _clean_text(summary),
                "published": _clean_text(pub),
                "published_parsed": None,
                "updated": _clean_text(upd),
                "updated_parsed": None,
                "source": {"title": _clean_text(src_title), "href": ""},
                "thumbnail": "",
            })
        if len(entries) >= 150:
            break

    if entries:
        return entries

    for m in re.finditer(r"<entry\b[^>]*>(.*?)</entry>", text, re.S | re.I):
        blk = m.group(1)
        title = _tag_val(blk, "title")
        m_link = re.search(r'<link\b[^>]*href=["\']([^"\']+)["\']', blk, re.I)
        link = m_link.group(1).strip() if m_link else _tag_val(blk, "link", "id")
        if link and feed_url and not link.startswith(("http://", "https://")):
            link = urljoin(feed_url, link)
        link = _unwrap_aggregator_link(link)
        summary = _tag_val(blk, "summary", "content")
        pub = _tag_val(blk, "published", "created")
        upd = _tag_val(blk, "updated")
        if title and link:
            entries.append({
                "title": _clean_text(title),
                "link": link,
                "summary": _clean_text(summary),
                "published": _clean_text(pub),
                "published_parsed": None,
                "updated": _clean_text(upd),
                "updated_parsed": None,
                "source": {"title": "", "href": ""},
                "thumbnail": "",
            })
        if len(entries) >= 150:
            break

    return entries


def _xml_text(el: ET.Element, tags: tuple[str, ...]) -> str:
    for t in tags:
        child = el.find(t)
        if child is not None and child.text:
            return child.text.strip()
    return ""


# ---------------------------------------------------------------------------
# HTML thematic section parsing & RSS autodiscovery (bs4 + stdlib fallback)
# ---------------------------------------------------------------------------
class _SectionHTMLParser(HTMLParser):
    """Dependency-free HTML parser for thematic sections: feeds, JSON-LD, and article cards."""

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.discovered_feeds: list[str] = []
        self.jsonld_blocks: list[str] = []
        self.cards: list[dict[str, str]] = []
        self._in_jsonld = False
        self._jsonld_buf: list[str] = []
        self._card_stack: list[dict[str, Any]] = []
        self._in_a = False
        self._a_href = ""
        self._a_title_attr = ""
        self._a_text: list[str] = []
        self._in_time = False
        self._time_attr = ""
        self._time_text: list[str] = []
        self._in_skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attr = {k.lower(): (v or "") for k, v in attrs}
        if tag in ("nav", "footer", "header", "script", "style", "noscript", "svg"):
            if tag == "script" and "ld+json" in attr.get("type", "").lower():
                self._in_jsonld = True
                self._jsonld_buf = []
                return
            self._in_skip += 1
            return

        if tag == "link":
            rel = attr.get("rel", "").lower()
            typ = attr.get("type", "").lower()
            href = attr.get("href", "").strip()
            if href and ("rss" in typ or "atom" in typ or ("alternate" in rel and ("xml" in typ or "feed" in href.lower() or "rss" in href.lower()))):
                full = urljoin(self.base_url, href)
                if full not in self.discovered_feeds:
                    self.discovered_feeds.append(full)

        if self._in_skip:
            return

        if tag in ("article", "li", "div", "section"):
            self._card_stack.append({"text": [], "dates": [], "links": []})

        if tag == "a":
            href = attr.get("href", "").strip()
            if href and not href.startswith(("#", "javascript:", "mailto:", "tel:")):
                self._in_a = True
                self._a_href = urljoin(self.base_url, href)
                self._a_title_attr = attr.get("title", "").strip()
                self._a_text = []

        if tag == "time":
            self._in_time = True
            self._time_attr = attr.get("datetime", "").strip()
            self._time_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._in_jsonld:
            block = "".join(self._jsonld_buf).strip()
            if block:
                self.jsonld_blocks.append(block)
            self._in_jsonld = False
            self._jsonld_buf = []
            return

        if tag in ("nav", "footer", "header", "script", "style", "noscript", "svg"):
            if self._in_skip > 0:
                self._in_skip -= 1
            return

        if self._in_skip:
            return

        if tag == "time" and self._in_time:
            val = self._time_attr or " ".join(self._time_text).strip()
            if val and self._card_stack:
                self._card_stack[-1]["dates"].append(val)
            self._in_time = False

        if tag == "a" and self._in_a:
            txt = _clean_text(" ".join(self._a_text)) or self._a_title_attr
            if txt and 18 <= len(txt) <= 280 and self._a_href:
                if self._card_stack:
                    self._card_stack[-1]["links"].append((self._a_href, txt))
                else:
                    self.cards.append({"url": self._a_href, "title": txt, "card_text": txt, "card_date": ""})
            self._in_a = False

        if tag in ("article", "li", "div", "section") and self._card_stack:
            card = self._card_stack.pop()
            card_text = _clean_text(" ".join(card["text"]))[:1000]
            card_date = card["dates"][0] if card["dates"] else ""
            if card["links"]:
                for link_url, link_title in card["links"]:
                    self.cards.append({
                        "url": link_url,
                        "title": link_title,
                        "card_text": card_text or link_title,
                        "card_date": card_date,
                    })
            elif self._card_stack:
                # Propagate text/dates upward if no link was captured inside a nested div
                if card_text:
                    self._card_stack[-1]["text"].append(card_text)
                if card_date:
                    self._card_stack[-1]["dates"].append(card_date)

    def handle_data(self, data: str) -> None:
        if self._in_jsonld:
            self._jsonld_buf.append(data)
            return
        if self._in_skip:
            return
        if self._in_a:
            self._a_text.append(data)
        if self._in_time:
            self._time_text.append(data)
        if self._card_stack:
            stripped = data.strip()
            if stripped:
                self._card_stack[-1]["text"].append(stripped)


def _is_likely_nav_link(href: str, section_url: str) -> bool:
    """Detect shallow 1-segment category/hub URLs (e.g. /artificial-intelligence) vs real article URLs."""
    try:
        p = urlparse(href)
        sec_p = urlparse(section_url)
    except Exception:
        return False
    if normalize_domain(href) != normalize_domain(section_url):
        return False
    path = (p.path or "/").strip("/")
    if not path:
        return True
    parts = [seg for seg in path.split("/") if seg]
    if len(parts) == 1:
        slug = parts[0]
        # Single-segment article slugs usually have many words (>=3 hyphens) or numeric IDs/years
        if slug.count("-") < 3 and not re.search(r"\d{3,}", slug) and len(slug) < 35:
            return True
    if parts and parts[0].lower() in ("category", "tag", "topics", "topic", "section", "sections", "author"):
        return True
    # Another top-level section sibling (e.g. /supernatural-paranormal when crawling /articles/)
    sec_parts = [seg for seg in (sec_p.path or "/").strip("/").split("/") if seg]
    if sec_parts and len(parts) == 2 and parts[0] == sec_parts[0] and parts[1].count("-") < 2 and not re.search(r"\d", parts[1]):
        return True
    return False


def _prioritize_section_cards(cards: list[dict[str, str]], section_url: str) -> list[dict[str, str]]:
    """Filter out shallow hub links and rank cards with dates / deeper article paths first."""
    filtered: list[tuple[int, int, dict[str, str]]] = []
    sec_path = (urlparse(section_url).path or "/").rstrip("/").lower()
    for idx, c in enumerate(cards):
        href = c.get("url", "")
        if _is_likely_nav_link(href, section_url):
            continue
        score = 0
        if c.get("card_date"):
            score += 4
        if sec_path and sec_path != "/" and sec_path in href.lower():
            score += 2
        if len(urlparse(href).path.strip("/").split("/")) >= 2:
            score += 1
        filtered.append((-score, idx, c))
    filtered.sort(key=lambda t: (t[0], t[1]))
    return [t[2] for t in filtered]


def extract_section_candidates(html_text: str, section_url: str) -> tuple[list[dict[str, str]], list[str]]:
    """Extract article candidates and autodiscovered RSS/Atom feeds from a thematic section page."""
    if not html_text:
        return [], []

    discovered_feeds: list[str] = []
    candidates: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    if _BeautifulSoup is not None:
        soup = _BeautifulSoup(html_text, "html.parser")
        for link_tag in soup.find_all("link"):
            rel = " ".join(link_tag.get("rel") or []).lower()
            typ = (link_tag.get("type") or "").lower()
            href = (link_tag.get("href") or "").strip()
            if href and ("rss" in typ or "atom" in typ or ("alternate" in rel and ("xml" in typ or "feed" in href.lower() or "rss" in href.lower()))):
                full = urljoin(section_url, href)
                if full not in discovered_feeds:
                    discovered_feeds.append(full)

        # JSON-LD ItemList / NewsArticle blocks embedded on listing pages
        for script_tag in soup.find_all("script", type="application/ld+json"):
            _extract_jsonld_section_items(script_tag.string or script_tag.get_text(), section_url, candidates, seen_urls)

        # Remove navigation/footer chrome before extracting cards
        for chrome in soup(["nav", "footer", "aside", "script", "style", "noscript"]):
            chrome.decompose()

        anchors = soup.select("article a[href], main a[href], h1 a[href], h2 a[href], h3 a[href], h4 a[href], .post a[href], .card a[href], a[href]")
        section_norm = normalize_url(section_url)
        for anchor in anchors:
            href = urljoin(section_url, (anchor.get("href") or "").strip())
            norm = normalize_url(href)
            if not norm or norm == section_norm or norm in seen_urls:
                continue
            if is_excluded_domain(href) or is_non_article_url(href):
                continue
            title = _clean_text(anchor.get_text(" ", strip=True) or anchor.get("title") or "")
            if len(title) < 20 or len(title) > 260:
                continue
            card = anchor.find_parent(["article", "li"]) or anchor.find_parent(["div", "section"])
            card_text = _clean_text(card.get_text(" ", strip=True))[:1000] if card else title
            time_el = card.find("time") if card else None
            card_date = (time_el.get("datetime") or time_el.get_text(" ", strip=True)) if time_el else ""
            seen_urls.add(norm)
            candidates.append({
                "url": href.split("#")[0],
                "title": title,
                "card_text": card_text,
                "card_date": card_date,
            })
        return _prioritize_section_cards(candidates, section_url), discovered_feeds

    # Stdlib fallback parser
    parser = _SectionHTMLParser(section_url)
    try:
        parser.feed(html_text)
    except Exception:
        pass
    discovered_feeds.extend(parser.discovered_feeds)
    for block in parser.jsonld_blocks:
        _extract_jsonld_section_items(block, section_url, candidates, seen_urls)

    section_norm = normalize_url(section_url)
    for card in parser.cards:
        href = card["url"]
        norm = normalize_url(href)
        if not norm or norm == section_norm or norm in seen_urls:
            continue
        if is_excluded_domain(href) or is_non_article_url(href):
            continue
        seen_urls.add(norm)
        candidates.append(card)
    return _prioritize_section_cards(candidates, section_url), discovered_feeds


def _extract_jsonld_section_items(
    raw_json: str,
    base_url: str,
    candidates: list[dict[str, str]],
    seen_urls: set[str],
) -> None:
    if not raw_json:
        return
    try:
        data = json.loads(raw_json)
    except Exception:
        return
    stack = data if isinstance(data, list) else [data]
    while stack:
        item = stack.pop(0)
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("@type") or "").lower()
        if item_type == "itemlist" and isinstance(item.get("itemListElement"), list):
            for elem in item["itemListElement"]:
                if isinstance(elem, dict):
                    stack.append(elem.get("item") if isinstance(elem.get("item"), dict) else elem)
            continue
        if "@graph" in item and isinstance(item["@graph"], list):
            stack.extend(item["@graph"])
        url = item.get("url") or item.get("@id") or ""
        headline = _clean_text(str(item.get("headline") or item.get("name") or ""))
        if isinstance(url, str) and url.startswith(("http", "/")) and len(headline) >= 20:
            full_url = urljoin(base_url, url)
            norm = normalize_url(full_url)
            if norm not in seen_urls and not is_excluded_domain(full_url) and not is_non_article_url(full_url):
                seen_urls.add(norm)
                candidates.append({
                    "url": full_url,
                    "title": headline,
                    "card_text": _clean_text(str(item.get("description") or headline)),
                    "card_date": str(item.get("datePublished") or item.get("dateCreated") or ""),
                })


# ---------------------------------------------------------------------------
# Sitemap & Sitemap-Index discovery
# ---------------------------------------------------------------------------
def parse_sitemap_xml(
    xml_bytes: bytes,
    *,
    topic_terms: tuple[str, ...],
    max_entries: int = 30,
) -> tuple[list[str], list[dict[str, str]]]:
    """Parse sitemap.xml / news-sitemap.xml / sitemapindex.

    Returns (child_sitemap_urls, matching_article_records).
    """
    if not xml_bytes:
        return [], []
    try:
        root = ET.fromstring(xml_bytes)
    except Exception:
        return [], []

    child_sitemaps: list[str] = []
    articles: list[dict[str, str]] = []
    tag_l = root.tag.lower()

    if "sitemapindex" in tag_l:
        for sm in root.findall(".//{*}sitemap"):
            loc = _xml_text_ns(sm, "loc")
            lastmod = _xml_text_ns(sm, "lastmod")
            if loc and not is_excluded_domain(loc):
                child_sitemaps.append((lastmod, loc))
        # Prioritize newest / news sitemaps
        child_sitemaps.sort(key=lambda x: ("news" not in x[1].lower(), x[0] or ""), reverse=False)
        return [loc for _, loc in child_sitemaps[:4]], []

    for url_node in root.findall(".//{*}url"):
        loc = _xml_text_ns(url_node, "loc")
        if not loc or is_excluded_domain(loc) or is_non_article_url(loc):
            continue
        news_title = ""
        news_pub = ""
        for child in url_node:
            cname = child.tag.split("}")[-1].lower()
            if cname == "news":
                for sub in child:
                    sname = sub.tag.split("}")[-1].lower()
                    if sname == "title" and sub.text:
                        news_title = _clean_text(sub.text)
                    elif sname == "publication_date" and sub.text:
                        news_pub = sub.text.strip()
        lastmod = _xml_text_ns(url_node, "lastmod")
        slug_title = news_title or _title_from_slug(loc)
        hay = (loc + " " + slug_title).lower()
        if topic_terms and not any(t in hay for t in topic_terms):
            continue
        articles.append({
            "url": loc,
            "title": slug_title,
            "published": news_pub or lastmod,
            "date_is_authoritative": "1" if news_pub else "0",
        })
        if len(articles) >= max_entries:
            break

    return [], articles


def _xml_text_ns(el: ET.Element, local_name: str) -> str:
    for child in el:
        if child.tag.split("}")[-1].lower() == local_name and child.text:
            return child.text.strip()
    return ""


def _title_from_slug(url: str) -> str:
    path = urlparse(url).path.strip("/")
    if not path:
        return ""
    slug = path.rsplit("/", 1)[-1]
    slug = re.sub(r"\.[a-z0-9]{2,5}$", "", slug, flags=re.I)
    slug = re.sub(r"[-_]+", " ", slug).strip()
    return slug.capitalize()


# ---------------------------------------------------------------------------
# Discovery & Verification Engine
# ---------------------------------------------------------------------------
def _clean_text(value: str) -> str:
    if not value:
        return ""
    text = re.sub(r"<[^>]+>", " ", str(value))
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _source_topic_terms(ui_topic: str) -> tuple[str, ...]:
    spec = TOPIC_KEYWORDS.get(ui_topic, {})
    return tuple(spec.get("primary", ()))


def _score_story(
    *,
    ui_topic: str,
    title: str,
    summary: str,
    url: str,
    discovery_type: str,
    source_authority: float,
    relevance_score: float,
    published_dt: Optional[datetime],
    now: datetime,
) -> float:
    """Compute transparent multi-factor ranking score."""
    channel_weights = {
        "thematic_section": 0.32,
        "specialist_rss": 0.28,
        "sitemap": 0.22,
        "rss_feed": 0.16,
        "google_news": 0.14,
        "bing_news": 0.13,
        "fallback_search": 0.12,
    }
    score = channel_weights.get(discovery_type, 0.10)
    score += 0.35 * relevance_score
    score += 0.22 * max(0.0, min(1.0, source_authority))

    if published_dt is not None:
        score += 0.20  # Known real publication date bonus
        age_hours = max(0.0, (now - published_dt.astimezone(timezone.utc)).total_seconds() / 3600.0)
        if age_hours <= 24:
            score += 0.25
        elif age_hours <= 72:
            score += 0.20
        elif age_hours <= 168:
            score += 0.14
        elif age_hours <= 720:
            score += 0.08
        else:
            score += 0.03

    if len(summary or "") >= 120:
        score += 0.05
    if ui_topic == "UFOs & unexplained" and any(k in title.lower() for k in ("uap", "ufo", "unidentified aerial")):
        score += 0.08
    return round(score, 4)


def _record_noise_drop(telemetry: Optional[RunTelemetry], reason: str) -> None:
    if telemetry is None:
        return
    if "excluded_user_site" in reason:
        telemetry.inc_drop("ua_stena_blocked")
    else:
        telemetry.inc_drop("commerce_or_noise")


def _process_source(
    source: dict,
    ui_topic: str,
    period: str,
    date_from: str,
    date_to: str,
    now: datetime,
    rate_limiter: DomainRateLimiter,
    visited_urls: set[str],
    deadline: float,
    telemetry: Optional[RunTelemetry] = None,
) -> tuple[list[dict], int]:
    """Discover & validate articles from one catalog source (RSS -> thematic sections -> sitemaps)."""
    discovered: list[dict] = []
    filtered_count = 0
    strict_source = bool(source.get("strict_topic_match", True)) or (source.get("_category_priority", 0) > 0)
    feeds_to_check = list(source.get("feeds", []))
    discovered_extra_feeds: list[str] = []
    source_domain = source.get("domain", "")

    def _time_left(margin: float = 0.0) -> bool:
        return time.monotonic() < (deadline - margin)

    def _ingest_feed(feed_url: str) -> int:
        if not _time_left(1.0) or (telemetry and telemetry.is_domain_dead(source_domain)):
            return 0
        if telemetry:
            telemetry.inc("feeds_attempted")
        status, final_url, _, body = safe_http_get(
            feed_url,
            timeout=(2.5, 4.5),
            max_bytes=3_500_000,
            rate_limiter=rate_limiter,
            visited=visited_urls,
        )
        if status == 0:
            if telemetry:
                telemetry.inc("feeds_failed")
                telemetry.inc("timeout_count")
                telemetry.mark_domain_dead(source_domain)
            return 0
        if status >= 400 or not body:
            if telemetry:
                telemetry.inc("feeds_failed")
                telemetry.inc("error_count")
                if status in (401, 403, 406, 410, 429):
                    telemetry.mark_domain_dead(source_domain)
            return 0

        entries = parse_feed_entries(body, feed_url=final_url)
        if not entries:
            if telemetry:
                telemetry.inc("feeds_failed")
            return 0
        if telemetry:
            telemetry.inc("feeds_succeeded")

        is_specialist_feed = not strict_source
        dtype = "specialist_rss" if is_specialist_feed else "rss_feed"
        added = 0
        nonlocal filtered_count
        for entry in entries[:150]:
            if telemetry:
                telemetry.inc("raw_items_scanned")
            link = _entry_get(entry, "link", "") or ""
            title = _entry_get(entry, "title", "") or ""
            summary = _entry_get(entry, "summary", "") or ""
            src_info = _entry_get(entry, "source", {}) or {}
            src_name = _entry_get(src_info, "title", "") or source["name"]
            src_href = _entry_get(src_info, "href", "") or ("https://" + source["domain"])

            is_noise, n_reason = has_commerce_or_noise_signals(
                title=title,
                summary=summary,
                url=link,
                source_name=src_name,
                source_url=src_href,
            )
            if is_noise:
                filtered_count += 1
                _record_noise_drop(telemetry, n_reason)
                continue

            is_rel, rel_score, _ = evaluate_topic_relevance(
                ui_topic,
                title=title,
                summary=summary,
                url=link,
                from_thematic_section=is_specialist_feed,
                strict_source=strict_source,
            )
            if not is_rel:
                filtered_count += 1
                if telemetry:
                    telemetry.inc_drop("off_topic")
                continue

            pub_dt, is_date_only, date_src = extract_rss_entry_date(entry, now=now)
            if not matches_time_range(pub_dt, period, is_date_only=is_date_only, date_from=date_from, date_to=date_to, now=now):
                filtered_count += 1
                if telemetry:
                    telemetry.inc_drop("unknown_date" if pub_dt is None else "out_of_date_range")
                continue

            added += 1
            if telemetry:
                telemetry.inc("rss_results_accepted")
            discovered.append({
                "title": title,
                "link": link,
                "summary": summary[:650],
                "published": format_display_date(pub_dt, is_date_only),
                "published_dt": pub_dt,
                "date_is_only": is_date_only,
                "date_source": date_src,
                "source": src_name,
                "publisher_domain": normalize_domain(link) or source["domain"],
                "discovery_type": dtype,
                "feed_provider": f"RSS feed: {source['name']}",
                "authority": source["authority"],
                "relevance_score": rel_score,
                "thumbnail": _entry_get(entry, "thumbnail", "") or "",
            })
        return added

    _topic_url_tokens = {
        "UFOs & unexplained": ("ufo", "uap", "alien", "space"),
        "Paranormal": ("paranormal", "ghost", "haunt", "supernatural", "cryptid"),
        "Strange events & creatures": ("cryptid", "bigfoot", "creature", "animal", "weird", "unexplained", "strange"),
    }

    def _prioritize_urls_for_topic(urls: list[str]) -> list[str]:
        tokens = _topic_url_tokens.get(ui_topic, ())
        if not tokens or len(urls) <= 1:
            return urls
        return sorted(urls, key=lambda u: (0 if any(tok in u.lower() for tok in tokens) else 1))

    # 1. Check explicit RSS / Atom feeds first (fast, authoritative pubDates)
    feed_hits = 0
    for feed_url in _prioritize_urls_for_topic(feeds_to_check)[:3]:
        if not _time_left() or (telemetry and telemetry.is_domain_dead(source_domain)):
            break
        feed_hits += _ingest_feed(feed_url)

    # 2. Check Thematic Sections only when feeds yielded 0 hits (saves worker budget for more sources)
    if telemetry and telemetry.is_domain_dead(source_domain):
        return discovered, filtered_count

    sec_limit = (2 if not feeds_to_check else 1) if feed_hits == 0 else 0
    for sec_url in _prioritize_urls_for_topic(source.get("sections", []))[:sec_limit]:
        if not _time_left(1.5) or (telemetry and telemetry.is_domain_dead(source_domain)):
            break
        if telemetry:
            telemetry.inc("sections_attempted")
        status, final_url, ct, body = safe_http_get(
            sec_url,
            timeout=(2.5, 4.5),
            max_bytes=2_000_000,
            rate_limiter=rate_limiter,
            visited=visited_urls,
        )
        if status == 0:
            if telemetry:
                telemetry.inc("sections_failed")
                telemetry.inc("timeout_count")
                telemetry.mark_domain_dead(source_domain)
            continue
        if status >= 400 or "html" not in ct or not body:
            if telemetry:
                telemetry.inc("sections_failed")
                if status >= 400:
                    telemetry.inc("error_count")
                    if status in (401, 403, 406, 410, 429):
                        telemetry.mark_domain_dead(source_domain)
            continue
        if telemetry:
            telemetry.inc("sections_succeeded")

        html_text = body.decode("utf-8", errors="replace")
        cards, auto_feeds = extract_section_candidates(html_text, final_url)
        for af in auto_feeds:
            if (
                "comments/feed" not in af
                and "wp-json/oembed" not in af
                and af not in feeds_to_check
                and af not in discovered_extra_feeds
            ):
                discovered_extra_feeds.append(af)

        article_fetches = 0
        card_limit = 80 if source.get("id") in {
            "uapglobe", "ufosighting_report", "ufoindex", "ufosightingsdaily"
        } else 25
        for card in cards[:card_limit]:
            if not _time_left():
                break
            if telemetry:
                telemetry.inc("raw_items_scanned")
            art_url = card["url"]
            art_title = card["title"]
            card_text = card["card_text"]
            card_date = card["card_date"]

            is_noise, n_reason = has_commerce_or_noise_signals(
                title=art_title,
                summary=card_text,
                url=art_url,
                source_name=source["name"],
                source_url="https://" + source["domain"],
            )
            if is_noise:
                filtered_count += 1
                _record_noise_drop(telemetry, n_reason)
                continue

            is_rel, rel_score, _ = evaluate_topic_relevance(
                ui_topic,
                title=art_title,
                summary=card_text,
                url=art_url,
                from_thematic_section=True,
                strict_source=strict_source,
            )
            if not is_rel:
                filtered_count += 1
                if telemetry:
                    telemetry.inc_drop("off_topic")
                continue

            # Extract date from card/URL first; only fetch article page if date is missing
            pub_dt, is_date_only, date_src = (None, False, "unknown")
            if card_date:
                pub_dt, is_date_only = parse_date_string(card_date, now=now)
                if pub_dt:
                    date_src = "card:time"
            if pub_dt is None:
                pub_dt, is_date_only = _extract_date_from_snippet(card_text, now=now)
                if pub_dt:
                    date_src = "card:text"
            if pub_dt is None:
                pub_dt, is_date_only = extract_date_from_url(art_url)
                if pub_dt:
                    date_src = "url"

            summary_text = card_text if card_text != art_title else ""
            if pub_dt is None and article_fetches < 4 and _time_left(2.0):
                article_fetches += 1
                a_status, a_final, a_ct, a_body = safe_http_get(
                    art_url,
                    timeout=(2.0, 3.5),
                    max_bytes=800_000,
                    rate_limiter=rate_limiter,
                    visited=visited_urls,
                )
                if 200 <= a_status < 400 and "html" in a_ct and a_body:
                    a_html = a_body.decode("utf-8", errors="replace")
                    pub_dt, is_date_only, date_src = extract_html_publication_date(a_html, url=a_final, now=now)
                    if not summary_text:
                        m_desc = re.search(
                            r'<meta[^>]+(?:name|property)=["\'](?:description|og:description)["\'][^>]+content=["\']([^"\']+)',
                            a_html,
                            re.I,
                        )
                        if m_desc:
                            summary_text = _clean_text(m_desc.group(1))

            if not matches_time_range(pub_dt, period, is_date_only=is_date_only, date_from=date_from, date_to=date_to, now=now):
                filtered_count += 1
                if telemetry:
                    telemetry.inc_drop("unknown_date" if pub_dt is None else "out_of_date_range")
                continue

            if telemetry:
                telemetry.inc("section_results_accepted")
            discovered.append({
                "title": art_title,
                "link": art_url,
                "summary": summary_text[:650],
                "published": format_display_date(pub_dt, is_date_only),
                "published_dt": pub_dt,
                "date_is_only": is_date_only,
                "date_source": date_src,
                "source": source["name"],
                "publisher_domain": normalize_domain(art_url) or source["domain"],
                "discovery_type": "thematic_section",
                "feed_provider": f"Thematic section: {source['name']}",
                "authority": source["authority"],
                "relevance_score": rel_score,
            })

    # Process newly autodiscovered feeds when explicit feeds had zero hits
    if feed_hits == 0 and discovered_extra_feeds and not (telemetry and telemetry.is_domain_dead(source_domain)):
        for af_url in discovered_extra_feeds[:2]:
            if not _time_left():
                break
            _ingest_feed(af_url)

    # 3. Check Sitemaps if configured and still no articles found from feeds/sections
    if not discovered and source.get("sitemaps") and _time_left(1.5) and not (telemetry and telemetry.is_domain_dead(source_domain)):
        topic_terms = _source_topic_terms(ui_topic)
        for sm_url in source["sitemaps"][:1]:
            if not _time_left(1.5):
                break
            if telemetry:
                telemetry.inc("sitemaps_attempted")
            status, final_sm, _, body = safe_http_get(
                sm_url,
                timeout=(2.0, 3.5),
                max_bytes=1_500_000,
                rate_limiter=rate_limiter,
                visited=visited_urls,
            )
            if status < 200 or status >= 400 or not body:
                if telemetry and status == 0:
                    telemetry.inc("timeout_count")
                elif telemetry and status >= 400:
                    telemetry.inc("error_count")
                continue
            if telemetry:
                telemetry.inc("sitemaps_succeeded")
            children, sm_articles = parse_sitemap_xml(body, topic_terms=topic_terms, max_entries=20)
            for child_url in children[:2]:
                if not _time_left(1.5) or len(sm_articles) >= 20:
                    break
                cs, _, _, cbody = safe_http_get(
                    child_url,
                    timeout=(2.0, 3.5),
                    max_bytes=1_500_000,
                    rate_limiter=rate_limiter,
                    visited=visited_urls,
                )
                if 200 <= cs < 400 and cbody:
                    _, sub_arts = parse_sitemap_xml(cbody, topic_terms=topic_terms, max_entries=20)
                    sm_articles.extend(sub_arts)

            for item in sm_articles[:20]:
                if telemetry:
                    telemetry.inc("raw_items_scanned")
                art_url = item["url"]
                art_title = item["title"]
                is_noise, n_reason = has_commerce_or_noise_signals(
                    title=art_title,
                    summary="",
                    url=art_url,
                    source_name=source["name"],
                    source_url="https://" + source["domain"],
                )
                if is_noise:
                    filtered_count += 1
                    _record_noise_drop(telemetry, n_reason)
                    continue
                is_rel, rel_score, _ = evaluate_topic_relevance(
                    ui_topic,
                    title=art_title,
                    summary="",
                    url=art_url,
                    from_thematic_section=False,
                    strict_source=strict_source,
                )
                if not is_rel:
                    filtered_count += 1
                    if telemetry:
                        telemetry.inc_drop("off_topic")
                    continue
                pub_dt, is_date_only = parse_date_string(item.get("published", ""), now=now)
                date_src = "sitemap:news" if item.get("date_is_authoritative") == "1" and pub_dt else ("sitemap:lastmod" if pub_dt else "unknown")
                if not matches_time_range(pub_dt, period, is_date_only=is_date_only, date_from=date_from, date_to=date_to, now=now):
                    filtered_count += 1
                    if telemetry:
                        telemetry.inc_drop("unknown_date" if pub_dt is None else "out_of_date_range")
                    continue
                if telemetry:
                    telemetry.inc("sitemap_results_accepted")
                discovered.append({
                    "title": art_title,
                    "link": art_url,
                    "summary": "",
                    "published": format_display_date(pub_dt, is_date_only),
                    "published_dt": pub_dt,
                    "date_is_only": is_date_only,
                    "date_source": date_src,
                    "source": source["name"],
                    "publisher_domain": source["domain"],
                    "discovery_type": "sitemap",
                    "feed_provider": f"Sitemap: {source['name']}",
                    "authority": source["authority"],
                    "relevance_score": rel_score,
                })

    return discovered, filtered_count


_TOPIC_GOOGLE_QUERIES = {
    "UFOs & unexplained": (
        '("UFO spotted" OR "UFO sighting" OR "UAP spotted" OR "UAP sighting")',
        '("strange object in the sky" OR "mysterious object in the sky" OR "unusual object in the sky") (UFO OR UAP OR unidentified)',
        '("UFO caught on camera" OR "UFO captured on video" OR "UAP caught on camera" OR "mysterious object caught on camera")',
        '("mysterious lights in the sky" OR "strange lights in the sky" OR "glowing object in the sky") (UFO OR UAP OR unidentified)',
        '("residents saw" OR "locals spotted" OR "witnesses reported" OR "people spotted") (UFO OR UAP OR "strange object" OR "mysterious lights")',
        '("UFO over" OR "UAP over" OR "strange object over") (volcano OR city OR town OR ocean OR airport OR mountain OR Mexico OR Brazil)',
    ),
    "Paranormal": (
        '("ghost sighting" OR "ghost caught on camera" OR "haunted house" OR poltergeist OR apparition)',
        '("paranormal encounter" OR "strange noises" OR "shadow figure" OR "unexplained footsteps" OR "mysterious figure")',
        '(Bigfoot OR Sasquatch OR cryptid OR "strange creature" OR "mysterious creature" OR "unexplained encounter")',
        '(ghost OR haunting OR paranormal OR cryptid) (site:paranormalnews.media OR site:paranormalnews.com OR site:paranormalglobe.com OR site:paranormal.greenrobot.com OR site:kaseparanormal.co.uk OR site:coasttocoastam.com)',
    ),
    "Strange events & creatures": (
        '(Bigfoot OR Sasquatch OR cryptid OR Yeti OR "Loch Ness" OR Mothman OR Chupacabra)',
        '("strange creature" OR "mysterious creature" OR "unknown sea creature" OR "washed ashore" OR "mystery boom")',
        '("bizarre incident" OR "strange discovery" OR "unusual animal" OR "weird news" OR "odd news" OR "curious case")',
        '("strange creature" OR "mysterious creature" OR "deep-sea creature" OR Bigfoot OR cryptid OR "washed ashore") (site:dailymail.co.uk OR site:bbc.com OR site:theguardian.com OR site:livescience.com OR site:nypost.com OR site:nbcnews.com OR site:news.sky.com OR site:take.news OR site:pgdn.news)',
    ),
}

_TOPIC_BING_QUERIES = {
    "UFOs & unexplained": (
        "UFO UAP sighting",
        "Pentagon UFO report",
        "alien encounter UAP",
    ),
    "Paranormal": (
        "paranormal haunting ghost",
        "ghost sighting unexplained",
    ),
    "Strange events & creatures": (
        "Bigfoot Sasquatch cryptid",
        "mysterious creature washed ashore",
    ),
}


def _build_fallback_feeds(
    ui_topic: str,
    terms: str,
    gl: str,
    hl: str,
    period: str,
    sources: list[dict],
) -> list[tuple[str, str, str]]:
    """Construct Google News RSS fallback queries for the active topic."""
    when_hint = RANGE_QUERY_HINTS.get(period, "")
    base_exclude = "-site:ua-stena.info -site:www.ua-stena.info"
    hl_l = (hl or "en").lower()
    gl_u = (gl or "US").upper()

    feeds: list[tuple[str, str, str]] = []
    google_queries = _TOPIC_GOOGLE_QUERIES.get(ui_topic) or (terms,)
    for idx, gq in enumerate(google_queries):
        full_q = " ".join(part for part in (gq, when_hint, base_exclude) if part)
        lbl = "Google News" if idx < len(google_queries) - 1 else "Google News (Major Media)"
        feeds.append((
            "https://news.google.com/rss/search?q="
            + quote_plus(full_q)
            + f"&hl={hl_l}&gl={gl_u}&ceid={gl_u}:{hl_l}",
            lbl,
            "google",
        ))

    # Google News is the fallback discovery provider; curated specialist feeds are scanned separately.
    return feeds


def _strip_google_title_publisher(title: str, source_name: str) -> str:
    cleaned = (title or "").strip()
    pub = (source_name or "").strip()
    if pub and cleaned.lower().endswith(" - " + pub.lower()):
        return cleaned[: -(len(pub) + 3)].strip()
    return cleaned


def _fetch_fallback_results(
    ui_topic: str,
    terms: str,
    gl: str,
    hl: str,
    period: str,
    date_from: str,
    date_to: str,
    sources: list[dict],
    now: datetime,
    rate_limiter: DomainRateLimiter,
    visited_urls: set[str],
    deadline: float,
    telemetry: Optional[RunTelemetry] = None,
) -> tuple[list[dict], int]:
    """Run Google News RSS discovery with strict noise/topic/date filtering."""
    feeds = _build_fallback_feeds(ui_topic, terms, gl, hl, period, sources)
    raw_items: list[tuple[dict, str, str]] = []
    filtered = 0

    def _one(feed_url: str, label: str, engine: str) -> tuple[str, str, int, list[dict]]:
        if time.monotonic() >= deadline:
            return label, engine, 0, []
        if telemetry:
            telemetry.inc("google_queries_attempted" if engine == "google" else "bing_queries_attempted")
        status, final_url, _, body = safe_http_get(
            feed_url,
            timeout=(4.0, 10.0),
            max_bytes=1_500_000,
            rate_limiter=rate_limiter,
            visited=visited_urls,
        )
        if status in (0, 429, 503) and (time.monotonic() + 1.5) < deadline:
            time.sleep(0.45)
            status, final_url, _, body = safe_http_get(
                feed_url,
                timeout=(4.0, 10.0),
                max_bytes=1_500_000,
                rate_limiter=rate_limiter,
                cache=None,
                visited=None,
            )
        if 200 <= status < 400 and body:
            entries = parse_feed_entries(body, feed_url=final_url)
            if telemetry:
                if entries:
                    telemetry.inc("google_queries_succeeded" if engine == "google" else "bing_queries_succeeded")
                telemetry.inc("google_results_raw" if engine == "google" else "bing_results_raw", len(entries))
            return label, engine, status, entries
        if telemetry:
            telemetry.inc("google_errors" if engine == "google" else "bing_errors")
            telemetry.inc("timeout_count" if status == 0 else "error_count")
        return label, engine, status, []

    # Run the small fixed set of Google/Bing queries concurrently; two workers serialize
    # several 10-second network waits and can leave valid results stranded past the deadline.
    pool = ThreadPoolExecutor(max_workers=min(7, max(1, len(feeds))))
    try:
        futs = [pool.submit(_one, u, lbl, eng_name) for u, lbl, eng_name in feeds]
        pending = set(futs)
        while pending and time.monotonic() < deadline:
            rem = max(0.1, deadline - time.monotonic())
            done, pending = wait(pending, timeout=rem, return_when=FIRST_COMPLETED)
            for f in done:
                try:
                    lbl, eng_name, _, entries = f.result()
                    raw_items.extend((e, lbl, eng_name) for e in entries)
                except Exception:
                    if telemetry:
                        telemetry.inc("error_count")
        if pending and telemetry:
            telemetry.inc("timeout_count", len(pending))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    valid: list[dict] = []
    for entry, provider, engine in raw_items:
        if telemetry:
            telemetry.inc("raw_items_scanned")
        src_info = _entry_get(entry, "source", {}) or {}
        if isinstance(src_info, str):
            src_name = src_info.strip()
            src_href = ""
        else:
            src_name = str(_entry_get(src_info, "title", "") or "").strip()
            src_href = str(_entry_get(src_info, "href", "") or "").strip()
        link = _entry_get(entry, "link", "") or ""
        pub_domain = normalize_domain(src_href or link)
        if not src_name:
            src_name = pub_domain or "News source"
        raw_title = _entry_get(entry, "title", "") or ""
        title = _strip_google_title_publisher(raw_title, src_name) if engine == "google" else raw_title
        summary = _entry_get(entry, "summary", "") or ""

        is_noise, n_reason = has_commerce_or_noise_signals(
            title=title,
            summary=summary,
            url=link,
            source_name=src_name,
            source_url=src_href,
        )
        if is_noise:
            filtered += 1
            _record_noise_drop(telemetry, n_reason)
            continue

        is_rel, rel_score, _ = evaluate_topic_relevance(
            ui_topic,
            title=title,
            summary=summary,
            url=link,
            from_thematic_section=False,
            strict_source=True,
        )
        if not is_rel:
            filtered += 1
            if telemetry:
                telemetry.inc_drop("off_topic")
            continue

        pub_dt, is_date_only, date_src = extract_rss_entry_date(entry, now=now)
        if not matches_time_range(pub_dt, period, is_date_only=is_date_only, date_from=date_from, date_to=date_to, now=now):
            filtered += 1
            if telemetry:
                telemetry.inc_drop("unknown_date" if pub_dt is None else "out_of_date_range")
            continue

        if telemetry:
            telemetry.inc("google_results_accepted" if engine == "google" else "bing_results_accepted")
        valid.append({
            "title": title,
            "link": link,
            "summary": summary[:650],
            "published": format_display_date(pub_dt, is_date_only),
            "published_dt": pub_dt,
            "date_is_only": is_date_only,
            "date_source": date_src,
            "source": src_name,
            "publisher_domain": pub_domain,
            "discovery_type": "google_news" if engine == "google" else "bing_news",
            "feed_provider": provider,
            "authority": 0.78 if engine == "google" else 0.76,
            "relevance_score": rel_score,
            "thumbnail": _entry_get(entry, "thumbnail", "") or "",
        })

    return valid, filtered


def discover_and_rank_stories(
    ui_topic: str,
    terms: str,
    gl: str = "US",
    hl: str = "EN",
    period: str = "Past 7 days",
    limit: int = 15,
    *,
    date_from: str = "",
    date_to: str = "",
    max_catalog_sources: int = 120,
    budget_seconds: float = 28.0,
    enable_fallback: bool = False,
    now: Optional[datetime] = None,
) -> tuple[list[dict], int, dict]:
    """Run curated catalog discovery + filtering + ranking; news aggregators are disabled by default.

    Scans selected RSS/Atom feeds, thematic sections and sitemaps. Google News/Bing News
    can only run when explicitly enabled by a caller (not used by the web app).
    User's `limit` ONLY slices the final display output.
    Returns (ranked_stories[:limit], filtered_count, diagnostics).
    """
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    start_ts = time.monotonic()
    total_deadline = start_ts + budget_seconds
    # Scan focused specialist sources first; the web app disables news-aggregator fallback.
    direct_deadline = start_ts + (budget_seconds * 0.45 if enable_fallback else budget_seconds)
    fallback_deadline = start_ts + max(10.0, budget_seconds * 0.96)

    sources = get_sources_for_ui_topic(ui_topic)
    focus_ids = {
        "UFOs & unexplained": (
            "ufosightingsdaily", "latest_ufo_sightings", "ufowatch", "uapglobe",
            "ufosighting_report", "ufoindex", "thedailyalien", "tracktheunknown",
            "nuforc", "mufon", "openminds", "ufoinsight",
        ),
        "Paranormal": (
            "paranormalnews_media", "paranormalnews_com", "paranormaldaily",
            "kaseparanormal", "paranormalglobe", "paranormaldatabase",
            "ghostvillage", "ghosttheory", "phantomsandmonsters",
        ),
        "Strange events & creatures": (
            "skynews_strange", "take_news_odd", "pgdn_news", "strangesounds",
            "anomalist", "atlasobscura", "mentalfloss", "livescience",
            "cryptomundo", "bfro", "woodape",
        ),
    }.get(ui_topic, ())
    by_id = {src["id"]: src for src in sources}
    focused = [by_id[sid] for sid in focus_ids if sid in by_id]
    focused_ids = {src["id"] for src in focused}
    remaining = [src for src in sources if src["id"] not in focused_ids]
    selected_sources = (focused + remaining)[:max_catalog_sources]
    rate_limiter = DomainRateLimiter(min_interval=0.15, max_per_domain=10)
    agg_rate_limiter = DomainRateLimiter(min_interval=0.25, max_per_domain=12)
    visited_urls: set[str] = set()
    telemetry = RunTelemetry()

    raw_candidates: list[dict] = []
    filtered_count = 0
    checked_sources = 0

    used_fallback = bool(enable_fallback)
    fb_pool: Optional[ThreadPoolExecutor] = None
    fb_future = None
    if used_fallback:
        fb_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wgm-agg")
        fb_future = fb_pool.submit(
            _fetch_fallback_results,
            ui_topic,
            terms,
            gl,
            hl,
            period,
            date_from,
            date_to,
            sources,
            now_utc,
            agg_rate_limiter,
            visited_urls,
            fallback_deadline,
            telemetry,
        )

    pool = ThreadPoolExecutor(max_workers=min(8, max(1, len(selected_sources))))
    try:
        futs = [
            pool.submit(
                _process_source,
                src,
                ui_topic,
                period,
                date_from,
                date_to,
                now_utc,
                rate_limiter,
                visited_urls,
                direct_deadline,
                telemetry,
            )
            for src in selected_sources
        ]
        pending = set(futs)
        while pending and time.monotonic() < direct_deadline:
            rem = max(0.1, direct_deadline - time.monotonic())
            done, pending = wait(pending, timeout=rem, return_when=FIRST_COMPLETED)
            for f in done:
                checked_sources += 1
                try:
                    items, f_cnt = f.result()
                    raw_candidates.extend(items)
                    filtered_count += f_cnt
                except Exception:
                    telemetry.inc("error_count")
        if pending:
            telemetry.inc("timeout_count", len(pending))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    if fb_future is not None:
        try:
            rem_fb = max(0.2, total_deadline - time.monotonic())
            fb_items, fb_filtered = fb_future.result(timeout=rem_fb)
            raw_candidates.extend(fb_items)
            filtered_count += fb_filtered
        except Exception:
            telemetry.inc("timeout_count")
        finally:
            if fb_pool is not None:
                fb_pool.shutdown(wait=False, cancel_futures=True)

    ranked, dedup_filtered = deduplicate_and_rank(
        raw_candidates,
        ui_topic=ui_topic,
        now=now_utc,
        telemetry=telemetry,
    )
    filtered_count += dedup_filtered

    snap = telemetry.snapshot()
    diagnostics = {
        "catalog_sources_available": len(sources),
        "catalog_sources_queried": len(selected_sources),
        "catalog_sources_completed": checked_sources,
        "used_fallback": used_fallback,
        "elapsed_seconds": round(time.monotonic() - start_ts, 2),
        "raw_candidates": len(raw_candidates),
        "rejected_total": filtered_count,
        "passed_filter_count": len(raw_candidates),
        "total_qualified_found": len(ranked),
        "displayed_count": len(ranked[:limit]),
        **snap,
    }
    return ranked[:limit], filtered_count, diagnostics


def deduplicate_and_rank(
    candidates: list[dict],
    *,
    ui_topic: str,
    now: Optional[datetime] = None,
    telemetry: Optional[RunTelemetry] = None,
) -> tuple[list[dict], int]:
    """Deduplicate by normalized URL and title similarity, cap per-publisher density, and rank."""
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    seen_urls: set[str] = set()
    seen_titles: list[tuple[str, set[str]]] = []
    seen_title_keys: set[str] = set()
    publisher_day_counts: dict[tuple[str, str], int] = {}
    scored: list[dict] = []
    dropped = 0

    # Score every item first so the best discovery channel wins during deduplication
    for item in candidates:
        url = item.get("link", "")
        if is_user_excluded_site(url) or is_excluded_domain(url):
            dropped += 1
            if telemetry:
                telemetry.inc_drop("ua_stena_blocked" if is_user_excluded_site(url) else "commerce_or_noise")
            continue
        pub_dt = item.get("published_dt")
        score = _score_story(
            ui_topic=ui_topic,
            title=item.get("title", ""),
            summary=item.get("summary", ""),
            url=url,
            discovery_type=item.get("discovery_type", "rss_feed"),
            source_authority=float(item.get("authority", 0.75)),
            relevance_score=float(item.get("relevance_score", 0.6)),
            published_dt=pub_dt,
            now=now_utc,
        )
        enriched = dict(item)
        enriched["_rank_score"] = score
        scored.append(enriched)

    # Sort: dated items ALWAYS ahead of Unknown date; then highest rank score, then newest timestamp
    scored.sort(
        key=lambda x: (
            0 if x.get("published_dt") is not None else 1,
            -x.get("_rank_score", 0.0),
            -(x["published_dt"].timestamp() if x.get("published_dt") else 0.0),
        )
    )

    final_list: list[dict] = []
    for item in scored:
        norm_u = normalize_url(item.get("link", ""))
        if not norm_u or norm_u in seen_urls:
            dropped += 1
            if telemetry:
                telemetry.inc_drop("duplicate")
            continue

        raw_title = item.get("title", "")
        # Strip trailing "- Publisher" suffix when deduplicating
        clean_t = re.sub(r"\s+-\s+[^-]{2,50}$", "", raw_title).strip()
        title_key = re.sub(r"[^a-z0-9]+", " ", clean_t.lower()).strip()
        if not title_key or title_key in seen_title_keys:
            dropped += 1
            if telemetry:
                telemetry.inc_drop("duplicate")
            continue
        title_words = set(title_key.split())
        is_near_dup = False
        for prev_key, prev_words in seen_titles[-80:]:
            denom = max(len(title_words), len(prev_words), 1)
            if len(title_words & prev_words) / denom < 0.45:
                continue
            if SequenceMatcher(None, title_key, prev_key).ratio() >= 0.86:
                is_near_dup = True
                break
        if is_near_dup:
            dropped += 1
            if telemetry:
                telemetry.inc_drop("duplicate")
            continue

        pub_key = (item.get("publisher_domain") or item.get("source") or "unknown").lower()
        is_nuforc = "nuforc.org" in pub_key or "national ufo reporting center" in str(item.get("source", "")).lower()
        if is_nuforc:
            pub_key = "nuforc.org"
        # Cap each publisher across the whole search window, not separately per calendar day.
        # This prevents one prolific specialist feed from filling a 30-day result list.
        pub_limit = 6 if (ui_topic == "UFOs & unexplained" and is_nuforc) else 4
        p_day_key = (pub_key, "search_window")
        if publisher_day_counts.get(p_day_key, 0) >= pub_limit:
            dropped += 1
            if telemetry:
                telemetry.inc_drop("publisher_cap")
            continue

        seen_urls.add(norm_u)
        seen_title_keys.add(title_key)
        seen_titles.append((title_key, title_words))
        publisher_day_counts[p_day_key] = publisher_day_counts.get(p_day_key, 0) + 1

        # Strip internal fields before returning to UI
        clean_item = dict(item)
        clean_item.pop("_rank_score", None)
        clean_item.pop("published_dt", None)
        clean_item.pop("date_is_only", None)
        clean_item.pop("authority", None)
        clean_item.pop("relevance_score", None)
        final_list.append(clean_item)

    return final_list, dropped
