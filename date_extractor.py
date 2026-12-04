"""Accurate publication date extraction and timezone-aware range filtering."""

from __future__ import annotations

import calendar
import email.utils
import html
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Optional

TIME_RANGES = (
    "Past 24 hours",
    "Past 3 days",
    "Past 7 days",
    "Past 30 days",
    "Past 90 days",
    "Custom range",
    "Any time",
)

# Map UI period labels (including legacy "Past week") to day/hour windows
RANGE_HOURS = {
    "Past 24 hours": 24,
    "Past 3 days": 72,
    "Past 7 days": 168,
    "Past week": 168,
    "Past 30 days": 24 * 30,
    "Past 90 days": 24 * 90,
}

# Google News `when:` query hints (best-effort for fallback search only)
RANGE_QUERY_HINTS = {
    "Past 24 hours": "when:1d",
    "Past 3 days": "when:3d",
    "Past 7 days": "when:7d",
    "Past week": "when:7d",
    "Past 30 days": "when:30d",
    "Past 90 days": "when:90d",
    "Custom range": "",
    "Any time": "",
}

_PUBLISHED_META_KEYS = (
    "article:published_time",
    "og:article:published_time",
    "datepublished",
    "publishdate",
    "pubdate",
    "publish_date",
    "parsely-pub-date",
    "sailthru.date",
    "dc.date.issued",
    "dc.date.created",
    "dcterms.issued",
    "dcterms.created",
    "cxenseparse:recs:publishtime",
    "shareaholic:article_published_time",
    "date",
)

_MODIFIED_ATTR_TOKENS = ("updated", "modified", "lastmod", "edited")

_TZ_OFFSETS = {
    "UTC": 0,
    "GMT": 0,
    "Z": 0,
    "EST": -5,
    "EDT": -4,
    "CST": -6,
    "CDT": -5,
    "MST": -7,
    "MDT": -6,
    "PST": -8,
    "PDT": -7,
    "BST": 1,
    "CET": 1,
    "CEST": 2,
    "EET": 2,
    "EEST": 3,
}


def parse_date_string(
    raw_value: Any,
    *,
    now: Optional[datetime] = None,
) -> tuple[Optional[datetime], bool]:
    """Parse a date/datetime string into UTC datetime and `is_date_only` flag.

    Returns (None, False) if the string cannot be reliably parsed.
    Never invents a date when none is present.
    """
    if not raw_value:
        return None, False

    if isinstance(raw_value, datetime):
        dt = raw_value if raw_value.tzinfo else raw_value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc), False

    if isinstance(raw_value, date):
        return datetime(raw_value.year, raw_value.month, raw_value.day, tzinfo=timezone.utc), True

    if isinstance(raw_value, (tuple, list)) and len(raw_value) >= 6:
        try:
            ts = calendar.timegm(tuple(int(x) for x in raw_value[:6]) + (0, 0, 0))
            return datetime.fromtimestamp(ts, tz=timezone.utc), False
        except Exception:
            return None, False

    text = html.unescape(str(raw_value)).strip()
    if not text or len(text) > 200:
        # Try extracting a known date token from longer card snippets
        if len(text) > 200:
            return _extract_date_from_snippet(text, now=now)
        return None, False

    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    # 0. Unix epoch seconds (10 digits) or milliseconds (13 digits)
    if re.fullmatch(r"\d{10}(?:\.\d+)?", text):
        try:
            ts = float(text)
            if 946684800 <= ts <= 2524608000:  # 2000-01-01 .. 2050-01-01
                return datetime.fromtimestamp(ts, tz=timezone.utc), False
        except Exception:
            pass
    if re.fullmatch(r"\d{13}", text):
        try:
            ts = int(text) / 1000.0
            if 946684800 <= ts <= 2524608000:
                return datetime.fromtimestamp(ts, tz=timezone.utc), False
        except Exception:
            pass

    # 1. Pure date-only ISO / YYYY-MM-DD / YYYY/MM/DD
    m_date = re.fullmatch(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", text)
    if m_date:
        try:
            dt = datetime(int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3)), tzinfo=timezone.utc)
            return dt, True
        except ValueError:
            return None, False

    # 2. ISO-8601 datetime (with Z, offset, or space separator)
    iso_candidate = text
    if iso_candidate.endswith("Z"):
        iso_candidate = iso_candidate[:-1] + "+00:00"
    elif re.search(r"[+-]\d{4}$", iso_candidate):
        iso_candidate = iso_candidate[:-2] + ":" + iso_candidate[-2:]
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc), False
    except ValueError:
        pass

    # 3. RFC 822 / 2822 (RSS pubDate)
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc), False
    except Exception:
        pass

    # 4. Named timezone abbreviation at end (e.g. "Dec 3, 2026 14:30 EST")
    tz_match = re.match(r"^(.*?)\s+([A-Z]{2,5})$", text)
    if tz_match and tz_match.group(2) in _TZ_OFFSETS:
        offset_hours = _TZ_OFFSETS[tz_match.group(2)]
        inner_dt, date_only = parse_date_string(tz_match.group(1), now=now_utc)
        if inner_dt is not None and not date_only:
            tz = timezone(timedelta(hours=offset_hours))
            local_naive = inner_dt.replace(tzinfo=None)
            return local_naive.replace(tzinfo=tz).astimezone(timezone.utc), False

    # 5. Relative timestamps on cards/snippets ("3 hours ago", "yesterday", "2 days ago")
    lower = text.lower()
    if lower in ("today", "just now"):
        return now_utc, False
    if lower == "yesterday":
        return (now_utc - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0), True
    rel = re.search(r"\b(\d+)\s+(minute|min|mins|minutes|hour|hr|hrs|hours|day|days|week|weeks)\s+ago\b", lower)
    if rel:
        qty = int(rel.group(1))
        unit = rel.group(2)
        if unit.startswith("min"):
            return now_utc - timedelta(minutes=qty), False
        if unit.startswith(("hour", "hr")):
            return now_utc - timedelta(hours=qty), False
        if unit.startswith("day"):
            return now_utc - timedelta(days=qty), False
        if unit.startswith("week"):
            return now_utc - timedelta(weeks=qty), False

    # 6. Common human-readable date formats (date-only or date + time)
    cleaned = re.sub(r"\b(published|posted|on|updated|date)\s*:?\s*", "", text, flags=re.I).strip()
    cleaned = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", cleaned, flags=re.I)
    for fmt, is_date_only in (
        ("%B %d, %Y %I:%M %p", False),
        ("%b %d, %Y %I:%M %p", False),
        ("%B %d, %Y %H:%M", False),
        ("%b %d, %Y %H:%M", False),
        ("%Y-%m-%d %H:%M:%S", False),
        ("%Y-%m-%d %H:%M", False),
        ("%B %d, %Y", True),
        ("%b %d, %Y", True),
        ("%B %d %Y", True),
        ("%b %d %Y", True),
        ("%d %B %Y", True),
        ("%d %b %Y", True),
        ("%d %B, %Y", True),
        ("%d %b, %Y", True),
        ("%m/%d/%Y", True),
        ("%d.%m.%Y", True),
    ):
        try:
            dt = datetime.strptime(cleaned, fmt).replace(tzinfo=timezone.utc)
            return dt, is_date_only
        except ValueError:
            continue

    return _extract_date_from_snippet(text, now=now_utc)


def _extract_date_from_snippet(text: str, *, now: Optional[datetime] = None) -> tuple[Optional[datetime], bool]:
    """Extract embedded date from a larger card/URL/text block."""
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    # ISO timestamp anywhere in snippet
    m_iso = re.search(r"\b(20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\b", text)
    if m_iso:
        return parse_date_string(m_iso.group(1), now=now_utc)

    # YYYY-MM-DD or YYYY/MM/DD
    m_ymd = re.search(r"(?:^|[^\d])(20\d{2})[-/](0?[1-9]|1[0-2])[-/](0?[1-9]|[12]\d|3[01])(?:[^\d]|$)", text)
    if m_ymd:
        try:
            dt = datetime(int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3)), tzinfo=timezone.utc)
            return dt, True
        except ValueError:
            pass

    # Month Day, Year (e.g. "December 3, 2026" or "Dec 3 2026")
    m_mdy = re.search(
        r"\b(January|February|March|April|May|June|July|August|September|October|November|December|"
        r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})\b",
        text,
        re.I,
    )
    if m_mdy:
        month_str = m_mdy.group(1).rstrip(".")
        if month_str.lower() == "sept":
            month_str = "Sep"
        for fmt in ("%B %d %Y", "%b %d %Y"):
            try:
                dt = datetime.strptime(f"{month_str} {m_mdy.group(2)} {m_mdy.group(3)}", fmt).replace(tzinfo=timezone.utc)
                return dt, True
            except ValueError:
                continue

    # Day Month Year (e.g. "3 December 2026" or "03 Dec 2026")
    m_dmy = re.search(
        r"\b(\d{1,2})(?:st|nd|rd|th)?\s+"
        r"(January|February|March|April|May|June|July|August|September|October|November|December|"
        r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?,?\s+(20\d{2})\b",
        text,
        re.I,
    )
    if m_dmy:
        month_str = m_dmy.group(2).rstrip(".")
        if month_str.lower() == "sept":
            month_str = "Sep"
        for fmt in ("%d %B %Y", "%d %b %Y"):
            try:
                dt = datetime.strptime(f"{m_dmy.group(1)} {month_str} {m_dmy.group(3)}", fmt).replace(tzinfo=timezone.utc)
                return dt, True
            except ValueError:
                continue

    # Relative age inside card text
    rel = re.search(r"\b(\d+)\s+(minute|min|mins|minutes|hour|hr|hrs|hours|day|days)\s+ago\b", text, re.I)
    if rel:
        qty = int(rel.group(1))
        unit = rel.group(2).lower()
        if unit.startswith("min"):
            return now_utc - timedelta(minutes=qty), False
        if unit.startswith(("hour", "hr")):
            return now_utc - timedelta(hours=qty), False
        if unit.startswith("day"):
            return now_utc - timedelta(days=qty), False

    return None, False


def extract_date_from_url(url: str) -> tuple[Optional[datetime], bool]:
    """Extract YYYY/MM/DD publication path date from a canonical article URL if present."""
    if not url:
        return None, False
    m = re.search(r"/(20\d{2})/(0[1-9]|1[0-2])/(0[1-9]|[12]\d|3[01])(?:/|$|\b)", url)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
            return dt, True
        except ValueError:
            pass
    # Guardian-style /2026/dec/03/ URLs
    m_mon = re.search(
        r"/(20\d{2})/(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)/(0?[1-9]|[12]\d|3[01])(?:/|$)",
        url,
        re.I,
    )
    if m_mon:
        try:
            dt = datetime.strptime(f"{m_mon.group(1)} {m_mon.group(2)} {int(m_mon.group(3)):02d}", "%Y %b %d").replace(tzinfo=timezone.utc)
            return dt, True
        except ValueError:
            pass
    return None, False


def extract_rss_entry_date(entry: Any, *, now: Optional[datetime] = None) -> tuple[Optional[datetime], bool, str]:
    """Extract publication date from an RSS/Atom entry dict or object.

    Prioritizes publication fields over updated fields.
    Returns (published_dt, is_date_only, date_source).
    """
    if entry is None:
        return None, False, "unknown"

    def get(k: str, d: Any = None) -> Any:
        if isinstance(entry, dict):
            return entry.get(k, d)
        if hasattr(entry, "get"):
            try:
                return entry.get(k, d)
            except Exception:
                pass
        return getattr(entry, k, d)

    if get("published_parsed"):
        dt, is_date_only = parse_date_string(get("published_parsed"), now=now)
        if dt:
            return dt, is_date_only, "rss:published"

    for field in ("published", "pubDate", "dc_date", "created"):
        val = get(field)
        if val:
            dt, is_date_only = parse_date_string(val, now=now)
            if dt:
                return dt, is_date_only, f"rss:{field}"

    # Only fall back to updated if no publication date was supplied at all
    if get("updated_parsed"):
        dt, is_date_only = parse_date_string(get("updated_parsed"), now=now)
        if dt:
            return dt, is_date_only, "rss:updated_fallback"
    if get("updated"):
        dt, is_date_only = parse_date_string(get("updated"), now=now)
        if dt:
            return dt, is_date_only, "rss:updated_fallback"

    return None, False, "unknown"


class _HTMLDateMetadataParser(HTMLParser):
    """Dependency-free parser for meta tags, <time> elements, and JSON-LD scripts."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta_candidates: dict[str, str] = {}
        self.time_candidates: list[tuple[bool, str]] = []  # (is_modified_hint, raw_value)
        self.jsonld_blocks: list[str] = []
        self._in_time = False
        self._time_attr = ""
        self._time_is_modified = False
        self._time_text: list[str] = []
        self._in_jsonld = False
        self._jsonld_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attr = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            key = (attr.get("property") or attr.get("name") or attr.get("itemprop") or "").lower().strip()
            content = attr.get("content", "").strip()
            if key and content and key not in self.meta_candidates:
                self.meta_candidates[key] = content
        elif tag == "time":
            cls_id = (attr.get("class", "") + " " + attr.get("id", "") + " " + attr.get("itemprop", "")).lower()
            is_mod = any(tok in cls_id for tok in _MODIFIED_ATTR_TOKENS) and "publish" not in cls_id
            self._in_time = True
            self._time_attr = attr.get("datetime", "").strip()
            self._time_is_modified = is_mod
            self._time_text = []
        elif tag == "script" and "ld+json" in attr.get("type", "").lower():
            self._in_jsonld = True
            self._jsonld_buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "time" and self._in_time:
            raw = self._time_attr or " ".join(self._time_text).strip()
            if raw:
                self.time_candidates.append((self._time_is_modified, raw))
            self._in_time = False
            self._time_attr = ""
            self._time_text = []
        elif tag == "script" and self._in_jsonld:
            block = "".join(self._jsonld_buf).strip()
            if block:
                self.jsonld_blocks.append(block)
            self._in_jsonld = False
            self._jsonld_buf = []

    def handle_data(self, data: str) -> None:
        if self._in_time:
            self._time_text.append(data)
        elif self._in_jsonld:
            self._jsonld_buf.append(data)


def _extract_jsonld_published(raw_blocks: list[str], *, now: Optional[datetime] = None) -> tuple[Optional[datetime], bool]:
    for raw in raw_blocks:
        try:
            data = json.loads(raw)
        except Exception:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop(0)
            if isinstance(item, dict):
                # Prefer datePublished over dateCreated; never use dateModified here
                for field in ("datePublished", "dateCreated"):
                    val = item.get(field)
                    if val:
                        dt, is_date_only = parse_date_string(val, now=now)
                        if dt:
                            return dt, is_date_only
                graph = item.get("@graph")
                if isinstance(graph, list):
                    stack.extend(graph)
                for key in ("mainEntity", "mainEntityOfPage", "hasPart"):
                    sub = item.get(key)
                    if isinstance(sub, (dict, list)):
                        stack.extend(sub if isinstance(sub, list) else [sub])
    return None, False


def extract_html_publication_date(
    html_text: str,
    *,
    url: str = "",
    now: Optional[datetime] = None,
) -> tuple[Optional[datetime], bool, str]:
    """Extract authoritative publication date from article HTML.

    Priority order:
      1. Meta tags (`article:published_time`, `datePublished`, etc.)
      2. JSON-LD `datePublished` / `dateCreated`
      3. Non-modified `<time datetime="...">` / `<time>`
      4. URL date slug (`/YYYY/MM/DD/`)
    """
    if not html_text:
        dt_url, d_only = extract_date_from_url(url)
        return (dt_url, d_only, "url") if dt_url else (None, False, "unknown")

    parser = _HTMLDateMetadataParser()
    try:
        parser.feed(html_text)
    except Exception:
        pass

    # 1. Meta tags in strict priority order
    for key in _PUBLISHED_META_KEYS:
        raw = parser.meta_candidates.get(key)
        if raw:
            dt, is_date_only = parse_date_string(raw, now=now)
            if dt:
                return dt, is_date_only, f"meta:{key}"

    # 2. JSON-LD datePublished
    dt_ld, d_only_ld = _extract_jsonld_published(parser.jsonld_blocks, now=now)
    if dt_ld:
        return dt_ld, d_only_ld, "jsonld:datePublished"

    # 3. <time> tags (preferring non-modified ones)
    for is_mod, raw_time in sorted(parser.time_candidates, key=lambda x: 1 if x[0] else 0):
        if is_mod:
            continue
        dt, is_date_only = parse_date_string(raw_time, now=now)
        if dt:
            return dt, is_date_only, "html:time"

    # 4. URL date slug fallback
    dt_url, d_only_url = extract_date_from_url(url)
    if dt_url:
        return dt_url, d_only_url, "url"

    return None, False, "unknown"


def format_display_date(published_dt: Optional[datetime], is_date_only: bool = False) -> str:
    """Format UTC datetime for UI display or return 'Unknown date'."""
    if published_dt is None:
        return "Unknown date"
    utc_dt = published_dt.astimezone(timezone.utc)
    if is_date_only:
        return utc_dt.strftime("%Y-%m-%d")
    return utc_dt.strftime("%Y-%m-%d %H:%M UTC")


def matches_time_range(
    published_dt: Optional[datetime],
    period: str,
    *,
    is_date_only: bool = False,
    date_from: str = "",
    date_to: str = "",
    now: Optional[datetime] = None,
) -> bool:
    """Return True if an article's publication date satisfies the selected time filter.

    Strict rule: undated items ('Unknown date') are NEVER included when a specific
    time period or custom range is selected.
    """
    if period == "Any time":
        return True

    if published_dt is None:
        return False

    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    pub_utc = published_dt.astimezone(timezone.utc)

    # Reject clearly bogus far-future timestamps (> 6 hours ahead of UTC now)
    if pub_utc > now_utc + timedelta(hours=6):
        return False

    if period == "Custom range":
        start_dt = None
        end_dt = None
        if date_from:
            parsed_start, _ = parse_date_string(date_from.strip(), now=now_utc)
            if parsed_start:
                start_dt = parsed_start.replace(hour=0, minute=0, second=0, microsecond=0)
        if date_to:
            parsed_end, _ = parse_date_string(date_to.strip(), now=now_utc)
            if parsed_end:
                end_dt = parsed_end.replace(hour=23, minute=59, second=59, microsecond=999999)
        if start_dt and pub_utc < start_dt:
            return False
        if end_dt and pub_utc > end_dt:
            return False
        return True

    max_hours = RANGE_HOURS.get(period)
    if max_hours is None:
        return True

    cutoff = now_utc - timedelta(hours=max_hours)
    if is_date_only:
        # Date-only strings lack time-of-day; compare calendar date bounds inclusively
        # so an article dated "today" or within the last N calendar days isn't wrongly dropped
        # due to 00:00 UTC boundary.
        min_date = cutoff.date()
        max_date = now_utc.date()
        return min_date <= pub_utc.date() <= max_date

    return pub_utc >= cutoff
