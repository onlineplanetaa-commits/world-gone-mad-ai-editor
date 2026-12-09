"""Multi-channel open-web text uniqueness checker for World Gone Mad AI Editor."""

from __future__ import annotations

import base64
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass
import html
import json
import re
import time
import unicodedata
from typing import Callable
from urllib.parse import parse_qs, quote_plus, unquote, urlencode, urlparse
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

try:
    import requests as _requests
except ImportError:  # pragma: no cover
    _requests = None

try:
    from bs4 import BeautifulSoup as _BeautifulSoup
except ImportError:  # pragma: no cover
    _BeautifulSoup = None

try:
    import feedparser as _feedparser
except ImportError:  # pragma: no cover
    _feedparser = None

from sources_catalog import is_user_excluded_site, normalize_domain

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
APP_UA = "WorldGoneMadResearch/1.0 (https://world-gone-mad-ai-editor.onrender.com)"

PROVIDER_ORDER = (
    "Seznam Web",
    "Bing Web HTML",
    "Bing News RSS",
    "Google News RSS",
    "Wikipedia API",
    "DuckDuckGo HTML",
)

STOPWORDS = frozenset({
    "the", "and", "for", "that", "with", "this", "from", "have", "were", "was",
    "are", "has", "had", "but", "not", "you", "your", "his", "her", "she", "him",
    "their", "they", "them", "into", "its", "also", "than", "then", "when",
    "where", "what", "who", "whom", "whose", "which", "will", "would", "could",
    "should", "about", "after", "before", "been", "being", "there", "these",
    "those", "such", "more", "some", "very", "just", "like", "only", "over",
    "under", "other", "each", "most", "many", "much", "both", "while", "during",
    "through", "between", "because", "since", "until", "against", "within",
    "without", "does", "did", "can", "may", "might", "must", "shall",
})

BOILERPLATE_SHINGLES = frozenset({
    "all rights reserved",
    "cookie policy privacy policy",
    "privacy policy terms service",
    "terms use privacy policy",
    "sign up our newsletter",
    "subscribe our newsletter",
    "click here read more",
    "read more about story",
    "follow us social media",
})

BOILERPLATE_SENTENCE_HINTS = (
    "all rights reserved",
    "sign up for our",
    "subscribe to our newsletter",
    "cookie policy",
    "privacy policy",
    "terms of service",
    "terms and conditions",
    "follow us on",
    "click here to",
    "advertisement",
    "sponsored content",
)

NON_ARTICLE_HOSTS = frozenset({
    "youtube.com",
    "youtu.be",
    "facebook.com",
    "fb.com",
    "instagram.com",
    "tiktok.com",
    "x.com",
    "twitter.com",
    "linkedin.com",
    "pinterest.com",
    "reddit.com",
    "seznam.cz",
    "o-seznam.cz",
    "szn.cz",
    "bing.com",
    "google.com",
    "news.google.com",
    "duckduckgo.com",
    "yahoo.com",
})

BINARY_EXTENSIONS = (
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".zip", ".rar", ".mp3", ".mp4", ".avi", ".mov", ".jpg", ".jpeg", ".png", ".webp",
)

SEARCH_BLOCK_SIGNATURES = (
    ("anomaly.js", "CAPTCHA / проверка бота (anomaly.js)"),
    ("select all squares", "CAPTCHA с выбором изображений"),
    ("unusual traffic", "Блокировка из-за подозрительного трафика"),
    ("/sorry/index", "Google CAPTCHA (/sorry/index)"),
    ("cf-browser-verification", "Cloudflare проверка браузера"),
    ("attention required! | cloudflare", "Cloudflare блокировка"),
    ("just a moment...", "Cloudflare JS-проверка"),
    ("are you a robot", "Проверка «Я не робот»"),
    ("enable javascript and cookies", "Требуется JS и cookies (защита от ботов)"),
    ("sorry your network", "IP-подсеть заблокирована поисковиком"),
    ("inkapi error", "Ошибка шлюза поиска (INKApi Error)"),
    ("turnstile", "Cloudflare Turnstile проверка"),
)

PAGE_BLOCK_SIGNATURES = (
    "just a moment...",
    "attention required! | cloudflare",
    "cf-browser-verification",
    "enable javascript and cookies to continue",
    "checking your browser before accessing",
    "verify you are human",
    "access to this page has been denied",
    "please enable cookies",
    "pardon our interruption",
)


@dataclass
class FragmentSpec:
    fragment: str
    exact_phrase: str
    keyword_query: str


def clean_inline_text(value: str, limit: int = 500) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if limit and len(text) > limit:
        return text[: limit - 1].rstrip() + "…"
    return text


def normalize_for_comparison(text: str) -> str:
    value = html.unescape(str(text or ""))
    value = unicodedata.normalize("NFKC", value)
    # Strip invisible zero-width chars / soft hyphens that frequently split scraped words
    value = re.sub(r"[\u00ad\u200b\u200c\u200d\ufeff]", "", value)
    value = (
        value.replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u00a0", " ")
    )
    value = value.lower()
    # Normalize dotted acronyms like U.S. / U.K. / U.N. -> us / uk / un before punctuation stripping
    value = re.sub(r"\b([a-z])\.([a-z])\.(?:([a-z])\.)?", lambda m: "".join(g for g in m.groups() if g), value)
    # Strip English possessives so "Pentagon's" and "Pentagon" normalize identically
    value = re.sub(r"'s\b", "", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value


def tokenize_content_words(text: str) -> list[str]:
    norm = normalize_for_comparison(text)
    raw = re.findall(r"[a-z0-9]{2,}", norm)
    return [tok for tok in raw if tok not in STOPWORDS]


def extract_shingles(text: str, size: int = 5) -> set[str]:
    """Generate normalized 5-word content-token shingles with boilerplate protection."""
    tokens = tokenize_content_words(text)
    if len(tokens) < size:
        return set()
    out: set[str] = set()
    for i in range(len(tokens) - size + 1):
        gram = tokens[i : i + size]
        if len(set(gram)) < 3:
            continue
        shingle = " ".join(gram)
        if any(bp in shingle for bp in BOILERPLATE_SHINGLES):
            continue
        out.add(shingle)
    return out


def text_similarity_details(left: str, right: str, size: int = 5) -> tuple[int, int, set[str]]:
    """Return (similarity_pct, matched_shingle_count, matched_shingle_set)."""
    a = extract_shingles(left, size=size)
    b = extract_shingles(right, size=size)
    if not a or not b:
        return 0, 0, set()
    matched = a & b
    pct = round(100 * len(matched) / max(1, len(a)))
    if matched and pct == 0 and len(matched) >= 6:
        pct = 1
    return pct, len(matched), matched


def text_similarity(left: str, right: str) -> int:
    pct, _, _ = text_similarity_details(left, right)
    return pct


def _canonical_url(url: str) -> str:
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return ""
        qs = parse_qs(parsed.query, keep_blank_values=False)
        kept = {
            k: v
            for k, v in qs.items()
            if not k.lower().startswith("utm_")
            and k.lower() not in ("fbclid", "gclid", "mc_cid", "mc_eid", "ref", "oc")
        }
        query_str = urlencode(kept, doseq=True) if kept else ""
        path = parsed.path.rstrip("/") or "/"
        return f"{parsed.scheme.lower()}://{parsed.hostname.lower()}{path}" + (f"?{query_str}" if query_str else "")
    except Exception:
        return ""


def unwrap_search_url(url: str) -> str:
    """Decode wrapper/redirect URLs returned by Bing, Bing News, Yahoo, DuckDuckGo, Google."""
    current = html.unescape(str(url or "").strip())
    if not current:
        return ""
    try:
        parsed = urlparse(current)
        host = (parsed.hostname or "").lower()
        qs = parse_qs(parsed.query)

        # Bing HTML click tracker: /ck/a?...&u=a1aHR0cHM6Ly8...
        if "bing.com" in host and parsed.path.startswith("/ck/"):
            u_val = unquote((qs.get("u") or [""])[0]).strip()
            if u_val.startswith("a1") and len(u_val) > 4:
                b64 = u_val[2:].replace("-", "+").replace("_", "/")
                b64 += "=" * ((4 - len(b64) % 4) % 4)
                decoded = base64.b64decode(b64).decode("utf-8", errors="ignore").strip()
                if decoded.startswith(("http://", "https://")):
                    return decoded
            if u_val.startswith(("http://", "https://")):
                return u_val

        # Bing News RSS apiclick: /news/apiclick.aspx?...&url=https%3a%2f%2f...
        if "bing.com" in host and "url" in qs:
            target = unquote((qs.get("url") or [""])[0]).strip()
            if target.startswith(("http://", "https://")):
                return target

        # DuckDuckGo redirect: uddg=https%3A%2F%2F...
        if "uddg" in qs:
            target = unquote((qs.get("uddg") or [""])[0]).strip()
            if target.startswith(("http://", "https://")):
                return target

        # Google /url?q=... or /url?url=...
        if "google." in host and parsed.path == "/url":
            for key in ("q", "url"):
                target = unquote((qs.get(key) or [""])[0]).strip()
                if target.startswith(("http://", "https://")):
                    return target

        # Yahoo redirect: /RU=https%3a%2f%2f.../RK=
        if "yahoo.com" in host and "/RU=" in current:
            m = re.search(r"/RU=([^/]+)/", current)
            if m:
                target = unquote(m.group(1)).strip()
                if target.startswith(("http://", "https://")):
                    return target
    except Exception:
        pass
    return current


def _is_usable_candidate_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    # Research exclusions belong to the news-aggregation pipeline, not plagiarism
    # checking: a publisher's own previously published page must remain discoverable.
    parsed = urlparse(url)
    host = normalize_domain(parsed.hostname or "")
    if not host:
        return False
    if any(host == blocked or host.endswith("." + blocked) for blocked in NON_ARTICLE_HOSTS):
        return False
    path_lower = (parsed.path or "").lower()
    if any(path_lower.endswith(ext) for ext in BINARY_EXTENSIONS):
        return False
    if path_lower in ("", "/") and not parsed.query:
        return False
    return True


def _pick_exact_phrase(sentence: str) -> str:
    """Pick a high-signal 7-8 consecutive word phrase suitable for quoted web search."""
    cleaned = re.sub(r'["“”„«»()\[\]]', " ", sentence)
    raw_words = re.findall(r"[A-Za-z0-9][A-Za-z0-9'’-]*", cleaned)
    if len(raw_words) <= 8:
        return " ".join(raw_words)
    best_score = -1.0
    best_slice = raw_words[:8]
    window = 7 if len(raw_words) >= 12 else min(7, len(raw_words))
    for idx in range(0, len(raw_words) - window + 1):
        chunk = raw_words[idx : idx + window]
        score = 0.0
        for j, w in enumerate(chunk):
            low = w.lower()
            if low in STOPWORDS:
                continue
            score += 1.0 + min(len(w), 12) * 0.08
            if w[0].isupper() and j > 0:
                score += 1.3
            if any(ch.isdigit() for ch in w):
                score += 1.2
        if score > best_score:
            best_score = score
            best_slice = chunk
    return " ".join(best_slice)


def _pick_keyword_query(sentence: str, max_terms: int = 7) -> str:
    """Extract the most distinctive unquoted keywords, entities, dates, and organizations."""
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9'-]*", sentence)
    seen: set[str] = set()
    scored: list[tuple[float, int, str]] = []
    for idx, w in enumerate(words):
        low = w.lower().strip("'-")
        if len(low) < 2 or low in STOPWORDS or low in seen:
            continue
        seen.add(low)
        weight = min(len(low), 14) * 0.3
        if w[0].isupper():
            weight += 2.2 if idx > 0 else 0.8
        if w.isupper() and len(w) >= 2:
            weight += 1.2
        if any(ch.isdigit() for ch in w):
            weight += 1.8
        scored.append((weight, idx, w))
    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen = sorted(scored[:max_terms], key=lambda item: item[1])
    if not chosen:
        return " ".join(words[:max_terms])
    return " ".join(item[2] for item in chosen)


def _sentence_distinctiveness(sentence: str) -> float:
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9'-]*", sentence)
    if len(words) < 7:
        return 0.0
    low = sentence.lower()
    if any(hint in low for hint in BOILERPLATE_SENTENCE_HINTS):
        return -10.0
    content = [w for w in words if w.lower() not in STOPWORDS and len(w) >= 3]
    if len(content) < 4:
        return 0.0
    named = sum(1 for i, w in enumerate(words) if i > 0 and w[0].isupper())
    nums = sum(1 for w in words if any(ch.isdigit() for ch in w))
    return len(content) + named * 1.5 + nums * 1.3


def select_uniqueness_fragments(text: str, min_queries: int = 8, max_queries: int = 14) -> list[str]:
    """Select distinctive fragments spread evenly across start, middle, and end of the article."""
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if not cleaned:
        return []

    length = len(cleaned)
    if length <= 1200:
        desired = max(min_queries, 8)
    elif length <= 4500:
        desired = min(max_queries, 11)
    else:
        desired = max_queries
    desired = max(min_queries, min(max_queries, desired))

    raw_sentences = re.split(r"(?<=[.!?])\s+", cleaned)
    candidates: list[str] = []
    for sentence in raw_sentences:
        s = sentence.strip(" \t\r\n\"'“”")
        words = re.findall(r"[A-Za-zА-Яа-яЁё0-9'-]+", s)
        if len(words) < 8 or len(s) < 50:
            continue
        if _sentence_distinctiveness(s) < 2.0:
            continue
        candidates.append(s[:220])

    if len(candidates) < desired:
        all_words = cleaned.split()
        if len(all_words) <= 14:
            if not candidates:
                candidates = [cleaned[:220]]
        else:
            win = max(9, min(16, len(all_words) // max(4, desired // 2)))
            step = max(4, (len(all_words) - win) // max(1, desired - 1))
            window_candidates = []
            for start in range(0, max(1, len(all_words) - win + 1), step):
                chunk = " ".join(all_words[start : start + win]).strip(" \t\r\n\"'“”")
                if len(chunk) >= 40:
                    window_candidates.append(chunk[:220])
            merged = list(candidates)
            seen_prefixes = {c[:45].lower() for c in merged}
            for wc in window_candidates:
                if wc[:45].lower() not in seen_prefixes:
                    merged.append(wc)
                    seen_prefixes.add(wc[:45].lower())
            candidates = merged

    if len(candidates) <= desired:
        return candidates[:max_queries]

    indexes = [round(i * (len(candidates) - 1) / (desired - 1)) for i in range(desired)]
    picked: list[str] = []
    used_idx: set[int] = set()
    for idx in indexes:
        while idx in used_idx and idx + 1 < len(candidates):
            idx += 1
        if idx not in used_idx:
            used_idx.add(idx)
            picked.append(candidates[idx])
    return picked[:max_queries]


def build_fragment_specs(text: str, min_queries: int = 8, max_queries: int = 14) -> list[FragmentSpec]:
    fragments = select_uniqueness_fragments(text, min_queries=min_queries, max_queries=max_queries)
    specs: list[FragmentSpec] = []
    for frag in fragments:
        specs.append(
            FragmentSpec(
                fragment=frag,
                exact_phrase=_pick_exact_phrase(frag),
                keyword_query=_pick_keyword_query(frag, max_terms=7),
            )
        )
    return specs


def _http_get(
    url: str,
    *,
    headers: dict[str, str],
    timeout: tuple[float, float] = (5.0, 9.0),
) -> tuple[int, str, bytes]:
    if _requests is not None and hasattr(_requests, "get"):
        resp = _requests.get(url, headers=headers, timeout=timeout, allow_redirects=True)
        return int(resp.status_code), str(resp.text or ""), bytes(resp.content or b"")
    req = Request(url, headers=headers)
    with urlopen(req, timeout=timeout[1]) as resp:
        raw = resp.read(1_000_000)
        return int(getattr(resp, "status", 200)), raw.decode("utf-8", errors="replace"), raw


def _http_post(
    url: str,
    *,
    headers: dict[str, str],
    data: bytes,
    timeout: tuple[float, float] = (5.0, 9.0),
) -> tuple[int, str]:
    if _requests is not None and hasattr(_requests, "post"):
        resp = _requests.post(url, headers=headers, data=data, timeout=timeout)
        return int(resp.status_code), str(resp.text or "")
    req = Request(url, headers=headers, data=data, method="POST")
    with urlopen(req, timeout=timeout[1]) as resp:
        raw = resp.read(500_000)
        return int(getattr(resp, "status", 200)), raw.decode("utf-8", errors="replace")


def _detect_block_reason(status_code: int, body_text: str) -> str:
    low = (body_text or "").lower()
    if status_code in (403, 429, 503):
        if status_code == 429:
            return "HTTP 429 · лимит запросов / временная блокировка"
        if "sorry your network" in low:
            return f"HTTP {status_code} · подсеть заблокирована поисковиком"
        return f"HTTP {status_code} · доступ отклонён"
    if status_code == 202:
        for sig, msg in SEARCH_BLOCK_SIGNATURES:
            if sig in low:
                return f"HTTP 202 · {msg}"
        return "HTTP 202 · промежуточная страница проверки бота"
    if status_code >= 400:
        return f"HTTP {status_code} · ошибка ответа сервера"
    for sig, msg in SEARCH_BLOCK_SIGNATURES:
        if sig in low:
            return f"HTTP {status_code} · {msg}"
    return ""


def _parse_seznam_results(html_text: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    if _BeautifulSoup is not None:
        soup = _BeautifulSoup(html_text, "html.parser")
        if soup is not None and hasattr(soup, "select"):
            anchors = soup.select('a[data-e-a="heading"]') or soup.select("h3 a[href^='http']")
            for a in anchors:
                href = unwrap_search_url(str(a.get("href") or ""))
                title = clean_inline_text(a.get_text(" ", strip=True), 300)
                if not _is_usable_candidate_url(href) or not title:
                    continue
                canon = _canonical_url(href)
                if not canon or canon in seen:
                    continue
                seen.add(canon)
                snippet = ""
                parent = a.parent
                for _ in range(3):
                    if parent is None:
                        break
                    txt = clean_inline_text(parent.get_text(" ", strip=True), 600)
                    if len(txt) > len(title) + 30:
                        snippet = txt
                        break
                    parent = getattr(parent, "parent", None)
                items.append({
                    "title": title,
                    "link": href,
                    "domain": normalize_domain(urlparse(href).hostname or ""),
                    "excerpt": snippet[:360],
                })
            return items

    for m in re.finditer(
        r'<a[^>]*data-e-a="heading"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        html_text,
        re.S | re.I,
    ):
        href = unwrap_search_url(m.group(1))
        title = clean_inline_text(m.group(2), 300)
        if not _is_usable_candidate_url(href) or not title:
            continue
        canon = _canonical_url(href)
        if not canon or canon in seen:
            continue
        seen.add(canon)
        snippet_chunk = html_text[m.end() : m.end() + 900]
        snippet = clean_inline_text(snippet_chunk, 360)
        items.append({
            "title": title,
            "link": href,
            "domain": normalize_domain(urlparse(href).hostname or ""),
            "excerpt": snippet,
        })
    return items


def _parse_rss_items(raw_bytes: bytes, *, strip_bing_click: bool = False) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    if _feedparser is not None:
        try:
            parsed = _feedparser.parse(raw_bytes)
            entries = getattr(parsed, "entries", None) or (parsed.get("entries") if isinstance(parsed, dict) else [])
            for entry in entries or []:
                link = str(entry.get("link") or "").strip() if isinstance(entry, dict) else str(getattr(entry, "link", "") or "").strip()
                if strip_bing_click:
                    link = unwrap_search_url(link)
                title = clean_inline_text(
                    entry.get("title", "") if isinstance(entry, dict) else getattr(entry, "title", ""),
                    300,
                )
                summary = clean_inline_text(
                    (entry.get("summary") or entry.get("description") or "")
                    if isinstance(entry, dict)
                    else (getattr(entry, "summary", "") or getattr(entry, "description", "")),
                    500,
                )
                source_obj = entry.get("source") if isinstance(entry, dict) else getattr(entry, "source", None)
                source_url = ""
                source_title = ""
                if isinstance(source_obj, dict):
                    source_url = str(source_obj.get("href") or source_obj.get("url") or "")
                    source_title = str(source_obj.get("title") or "")
                elif source_obj is not None:
                    source_url = str(getattr(source_obj, "href", "") or getattr(source_obj, "url", "") or "")
                    source_title = str(getattr(source_obj, "title", "") or "")
                if link and title:
                    items.append({
                        "title": title,
                        "link": link,
                        "summary": summary[:360],
                        "source_url": source_url,
                        "source_title": source_title,
                    })
            if items:
                return items
        except Exception:
            pass

    try:
        root = ET.fromstring(raw_bytes.decode("utf-8", errors="replace"))
        for node in root.findall(".//item"):
            link = (node.findtext("link") or "").strip()
            if strip_bing_click:
                link = unwrap_search_url(link)
            title = clean_inline_text(node.findtext("title") or "", 300)
            summary = clean_inline_text(node.findtext("description") or "", 500)
            src_el = node.find("source")
            source_url = src_el.attrib.get("url", "") if src_el is not None else ""
            source_title = clean_inline_text(src_el.text or "", 120) if src_el is not None else ""
            if link and title:
                items.append({
                    "title": title,
                    "link": link,
                    "summary": summary[:360],
                    "source_url": source_url,
                    "source_title": source_title,
                })
    except Exception:
        pass
    return items


def _resolve_google_news_via_batchexecute(gnews_url: str) -> tuple[str, str]:
    parsed = urlparse(gnews_url)
    if parsed.hostname != "news.google.com" or "/articles/" not in parsed.path:
        return gnews_url, ""
    article_id = parsed.path.rsplit("/", 1)[-1]
    headers = {"User-Agent": APP_UA, "Accept-Language": "en-US,en;q=0.9"}
    try:
        status, page, _ = _http_get(f"https://news.google.com/rss/articles/{article_id}", headers=headers, timeout=(4.0, 7.0))
        if status >= 400:
            return "", f"HTTP {status}"
        sig = re.search(r'data-n-a-sg="([^"]+)"', page)
        ts = re.search(r'data-n-a-ts="(\d+)"', page)
        if not sig or not ts:
            return "", "no signature"
        inner = [
            "garturlreq",
            [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None, None, 0, 1],
             "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0],
            article_id, int(ts.group(1)), sig.group(1),
        ]
        outer = [[["Fbv4je", json.dumps(inner, separators=(",", ":"))]]]
        body = urlencode({"f.req": json.dumps(outer, separators=(",", ":"))}).encode("utf-8")
        post_headers = {
            "User-Agent": APP_UA,
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Origin": "https://news.google.com",
            "Referer": "https://news.google.com/",
            "X-Same-Domain": "1",
        }
        p_status, payload = _http_post("https://news.google.com/_/DotsSplashUi/data/batchexecute", headers=post_headers, data=body, timeout=(4.0, 7.0))
        if p_status == 429:
            return "", "HTTP 429"
        if p_status >= 400:
            return "", f"HTTP {p_status}"
        parts = payload.split("\n\n", 1)
        if len(parts) != 2:
            return "", "bad frame"
        frames = json.loads(parts[1])
        frame = next((x for x in frames if isinstance(x, list) and len(x) > 2 and x[0] == "wrb.fr" and x[1] == "Fbv4je"), None)
        if not frame or not frame[2]:
            return "", "empty frame"
        dest = json.loads(frame[2])[1]
        if dest and dest.startswith(("http://", "https://")) and "news.google.com" not in dest:
            return dest, ""
        return "", "invalid dest"
    except Exception as exc:
        msg = str(exc)
        if "429" in msg:
            return "", "HTTP 429"
        return "", type(exc).__name__


def _parse_google_news_html_results(html_text: str) -> list[dict[str, str]]:
    """Extract publisher article links from Google Search's News tab HTML."""
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    if _BeautifulSoup is None:
        return items
    soup = _BeautifulSoup(html_text, "html.parser")
    if soup is None or not hasattr(soup, "select"):
        return items
    for anchor in soup.select("a[href]"):
        raw_href = str(anchor.get("href") or "")
        if raw_href.startswith("/url?"):
            raw_href = "https://www.google.com" + raw_href
        href = unwrap_search_url(raw_href)
        title = clean_inline_text(anchor.get_text(" ", strip=True), 300)
        if len(title) < 12 or not _is_usable_candidate_url(href):
            continue
        canon = _canonical_url(href)
        if not canon or canon in seen:
            continue
        if re.fullmatch(r"(?:https?://)?[\w.-]+(?:/.*)?", title, re.I):
            continue
        seen.add(canon)
        snippet = ""
        parent = anchor.parent
        for _ in range(4):
            if parent is None:
                break
            candidate = clean_inline_text(parent.get_text(" ", strip=True), 700)
            if len(candidate) > len(title) + 25:
                snippet = candidate
                break
            parent = getattr(parent, "parent", None)
        items.append({
            "title": title,
            "link": href,
            "domain": normalize_domain(urlparse(href).hostname or ""),
            "excerpt": snippet[:360],
        })
    return items


def _parse_bing_html_results(html_text: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    if _BeautifulSoup is not None:
        soup = _BeautifulSoup(html_text, "html.parser")
        if soup is not None and hasattr(soup, "select"):
            for node in soup.select("li.b_algo"):
                anchor = node.select_one("h2 a") or node.select_one(".b_title a") or node.select_one("a[href^='http']")
                if not anchor:
                    continue
                raw_href = str(anchor.get("href") or "")
                href = unwrap_search_url(raw_href)
                # Fallback to visible <cite> URL if Bing tracking link could not be decoded
                if ("bing.com/ck/" in href or not href.startswith(("http://", "https://"))) and node.select_one("cite"):
                    cite_text = clean_inline_text(node.select_one("cite").get_text(" ", strip=True), 300)
                    if cite_text and " › " not in cite_text:
                        cand_cite = cite_text if cite_text.startswith(("http://", "https://")) else "https://" + cite_text
                        if _is_usable_candidate_url(cand_cite):
                            href = cand_cite
                title = clean_inline_text(anchor.get_text(" ", strip=True), 300)
                snip_el = node.select_one("p") or node.select_one(".b_caption")
                summary = clean_inline_text(snip_el.get_text(" ", strip=True) if snip_el else "", 400)
                if not _is_usable_candidate_url(href) or not title:
                    continue
                canon = _canonical_url(href)
                if not canon or canon in seen:
                    continue
                seen.add(canon)
                items.append({
                    "title": title,
                    "link": href,
                    "domain": normalize_domain(urlparse(href).hostname or ""),
                    "excerpt": summary[:360],
                })
            return items

    for m in re.finditer(r'<li[^>]*class="[^"]*b_algo[^"]*"[^>]*>(.*?)</li>', html_text, re.S | re.I):
        block = m.group(1)
        am = re.search(r'<h2[^>]*>.*?<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.S | re.I)
        if not am:
            continue
        href = unwrap_search_url(am.group(1))
        title = clean_inline_text(am.group(2), 300)
        if not _is_usable_candidate_url(href) or not title:
            continue
        canon = _canonical_url(href)
        if not canon or canon in seen:
            continue
        seen.add(canon)
        items.append({
            "title": title,
            "link": href,
            "domain": normalize_domain(urlparse(href).hostname or ""),
            "excerpt": clean_inline_text(block, 360),
        })
    return items


def _parse_ddg_html_results(html_text: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    if _BeautifulSoup is not None:
        soup = _BeautifulSoup(html_text, "html.parser")
        if soup is not None and hasattr(soup, "select"):
            for node in soup.select(".result"):
                anchor = node.select_one(".result__a")
                if not anchor:
                    continue
                href = unwrap_search_url(str(anchor.get("href") or ""))
                title = clean_inline_text(anchor.get_text(" ", strip=True), 300)
                snip = node.select_one(".result__snippet")
                summary = clean_inline_text(snip.get_text(" ", strip=True) if snip else "", 400)
                if not _is_usable_candidate_url(href) or not title:
                    continue
                canon = _canonical_url(href)
                if not canon or canon in seen:
                    continue
                seen.add(canon)
                items.append({
                    "title": title,
                    "link": href,
                    "domain": normalize_domain(urlparse(href).hostname or ""),
                    "excerpt": summary[:360],
                })
            return items
    return items


def extract_best_matching_fragment(article_text: str, page_text: str, max_len: int = 360) -> str:
    """Find the actual passage in the downloaded page that overlaps the submitted article most strongly."""
    if not page_text:
        return ""
    art_5 = extract_shingles(article_text, size=5)
    art_3 = extract_shingles(article_text, size=3)
    if not art_5 and not art_3:
        return ""

    cleaned = re.sub(r"\s+", " ", html.unescape(page_text)).strip()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if len(s.strip()) >= 45]
    if not sentences:
        return cleaned[:max_len]

    best_score = 0.0
    best_passage = ""
    windows = list(sentences)
    for i in range(len(sentences) - 1):
        pair = f"{sentences[i]} {sentences[i + 1]}"
        if len(pair) <= max_len + 80:
            windows.append(pair)

    for candidate in windows:
        s5 = extract_shingles(candidate, size=5)
        s3 = extract_shingles(candidate, size=3)
        score5 = len(s5 & art_5)
        score3 = len(s3 & art_3)
        score = score5 * 5.0 + score3 * 1.2
        if score > best_score:
            best_score = score
            best_passage = candidate

    if not best_passage or best_score <= 0:
        return ""
    if len(best_passage) > max_len:
        cut = best_passage[: max_len - 1].rsplit(" ", 1)[0]
        return (cut or best_passage[: max_len - 1]).rstrip() + "…"
    return best_passage


def is_bot_wall_page(page_text: str) -> bool:
    low = (page_text or "").lower()
    if not low.strip():
        return True
    return any(sig in low for sig in PAGE_BLOCK_SIGNATURES)


def _select_indices(total: int, count: int) -> list[int]:
    if total <= count:
        return list(range(total))
    if count <= 1:
        return [0]
    return sorted({round(i * (total - 1) / (count - 1)) for i in range(count)})


def _provider_status_ru(status: str) -> str:
    return {
        "ok": "Работает",
        "empty": "Нет совпадений",
        "blocked": "Заблокирован",
        "error": "Ошибка",
    }.get(status, status)


def _select_candidates_for_fetch(
    ranked_candidates: list[dict],
    limit: int = 36,
    per_provider_quota: int = 5,
) -> list[dict]:
    """Select up to `limit` candidates while ensuring every provider that found URLs gets checked."""
    selected: list[dict] = []
    selected_links: set[str] = set()

    # Phase 1: Fair per-provider quota so providers with fewer query hits (e.g. Bing Web HTML) are never starved
    for provider in PROVIDER_ORDER:
        taken = 0
        for cand in ranked_candidates:
            if taken >= per_provider_quota or len(selected) >= limit:
                break
            if provider in cand["providers"] and cand["link"] not in selected_links:
                selected.append(cand)
                selected_links.add(cand["link"])
                taken += 1

    # Phase 2: Fill remaining slots strictly by highest rank score
    for cand in ranked_candidates:
        if len(selected) >= limit:
            break
        if cand["link"] not in selected_links:
            selected.append(cand)
            selected_links.add(cand["link"])

    return selected


def _extract_headline_search_phrase(article_text: str) -> str:
    """Use a likely pasted headline as a dedicated search signal, separate from body fragments."""
    for raw_line in str(article_text or "").splitlines():
        line = clean_inline_text(raw_line, limit=220)
        line = re.sub(r"^\s*(?:#{1,6}\s*|title\s*:\s*|headline\s*:\s*)", "", line, flags=re.I)
        words = re.findall(r"[A-Za-z0-9][A-Za-z0-9'’-]*", line)
        if len(words) >= 5 and _sentence_distinctiveness(line) >= 3:
            return " ".join(words[:16])
    return ""


def run_uniqueness_check(
    article_text: str,
    fetch_page_fn: Callable[[str], tuple[str, str]],
) -> dict:
    """Execute thorough multi-channel web uniqueness check with honest scoring and diagnostics."""
    t_start = time.monotonic()
    hard_deadline = t_start + 88.0  # Stay safely inside Render's 120s Gunicorn timeout
    specs = build_fragment_specs(article_text, min_queries=8, max_queries=14)
    article_shingles = extract_shingles(article_text, size=5)
    article_tokens = set(tokenize_content_words(article_text))

    browser_headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Upgrade-Insecure-Requests": "1",
    }
    rss_headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/rss+xml, application/xml, text/xml, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    wiki_headers = {
        "User-Agent": APP_UA,
        "Accept": "application/json",
    }

    provider_stats: dict[str, dict] = {
        name: {
            "provider": name,
            "status": "empty",
            "http_codes": [],
            "queries_sent": 0,
            "urls_found": 0,
            "pages_fetched": 0,
            "pages_failed": 0,
            "latencies_ms": [],
            "reason": "",
        }
        for name in PROVIDER_ORDER
    }

    def _record_probe(name: str, code: int | None, latency_ms: int, reason: str = "") -> None:
        st = provider_stats[name]
        st["queries_sent"] += 1
        st["latencies_ms"].append(latency_ms)
        if code is not None and code not in st["http_codes"]:
            st["http_codes"].append(code)
        if reason and not st["reason"]:
            st["reason"] = reason

    candidates_map: dict[str, dict] = {}
    domain_counts: dict[str, int] = {}

    def _add_candidate(item: dict, provider_name: str, query_idx: int) -> bool:
        link = str(item.get("link") or "").strip()
        if not _is_usable_candidate_url(link):
            return False
        canon = _canonical_url(link)
        if not canon:
            return False
        host = normalize_domain(urlparse(link).hostname or "")
        if canon in candidates_map:
            rec = candidates_map[canon]
            if provider_name not in rec["providers"]:
                rec["providers"].add(provider_name)
                provider_stats[provider_name]["urls_found"] += 1
            rec["query_hits"].add(query_idx)
            if not rec.get("excerpt") and item.get("excerpt"):
                rec["excerpt"] = item["excerpt"]
            return False
        if domain_counts.get(host, 0) >= 2:
            return False
        domain_counts[host] = domain_counts.get(host, 0) + 1
        candidates_map[canon] = {
            "title": clean_inline_text(item.get("title") or host, 260),
            "link": link,
            "domain": host,
            "excerpt": clean_inline_text(item.get("excerpt") or "", 360),
            "providers": {provider_name},
            "query_hits": {query_idx},
        }
        provider_stats[provider_name]["urls_found"] += 1
        return True

    # ---- Channel runners ----
    def run_seznam() -> None:
        name = "Seznam Web"
        blocked_flag = {"hit": False}
        fallback_indices = set(_select_indices(len(specs), min(10, len(specs))))

        def query_one(idx: int, spec: FragmentSpec) -> tuple[int, list[dict[str, str]], bool]:
            if blocked_flag["hit"] or time.monotonic() > hard_deadline - 25:
                return idx, [], False
            q_exact = f'"{spec.exact_phrase}"'
            t0 = time.monotonic()
            exact_hits: list[dict[str, str]] = []
            try:
                status, body, _ = _http_get(
                    "https://search.seznam.cz/?q=" + quote_plus(q_exact),
                    headers=browser_headers,
                    timeout=(4.5, 8.0),
                )
                ms = int((time.monotonic() - t0) * 1000)
                blk = _detect_block_reason(status, body)
                if blk:
                    _record_probe(name, status, ms, blk)
                    blocked_flag["hit"] = True
                    return idx, [], True
                _record_probe(name, status, ms)
                exact_hits = _parse_seznam_results(body)
            except Exception as exc:
                _record_probe(name, None, int((time.monotonic() - t0) * 1000), type(exc).__name__)
                return idx, [], False

            # Run keyword fallback on spread fragments when exact hits are sparse (< 2)
            kw_hits: list[dict[str, str]] = []
            if len(exact_hits) < 2 and idx in fallback_indices and spec.keyword_query and not blocked_flag["hit"]:
                t1 = time.monotonic()
                try:
                    status2, body2, _ = _http_get(
                        "https://search.seznam.cz/?q=" + quote_plus(spec.keyword_query),
                        headers=browser_headers,
                        timeout=(4.5, 8.0),
                    )
                    ms2 = int((time.monotonic() - t1) * 1000)
                    blk2 = _detect_block_reason(status2, body2)
                    if blk2:
                        _record_probe(name, status2, ms2, blk2)
                        blocked_flag["hit"] = True
                        return idx, exact_hits, True
                    _record_probe(name, status2, ms2)
                    kw_hits = _parse_seznam_results(body2)
                except Exception as exc:
                    _record_probe(name, None, int((time.monotonic() - t1) * 1000), type(exc).__name__)
            return idx, exact_hits + kw_hits, False

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(query_one, i, sp) for i, sp in enumerate(specs)]
            any_blocked = False
            for f in as_completed(futs):
                idx, hits, blk = f.result()
                any_blocked = any_blocked or blk
                for item in hits[:6]:
                    _add_candidate(item, name, idx)
        st = provider_stats[name]
        if st["urls_found"] > 0:
            st["status"] = "ok"
            st["reason"] = f"HTTP 200 · найдено URL: {st['urls_found']}"
        elif any_blocked or blocked_flag["hit"]:
            st["status"] = "blocked"
        elif st["http_codes"] and 200 in st["http_codes"]:
            st["status"] = "empty"
            st["reason"] = "HTTP 200 · совпадения не найдены"
        elif st["reason"]:
            st["status"] = "error"
        else:
            st["status"] = "empty"
            st["reason"] = "HTTP 200 · совпадения не найдены"

    def run_bing_news_rss() -> None:
        name = "Bing News RSS"
        picked_indices = _select_indices(len(specs), min(7, len(specs)))

        def query_one(idx: int) -> tuple[int, list[dict[str, str]]]:
            if time.monotonic() > hard_deadline - 25:
                return idx, []
            spec = specs[idx]
            t0 = time.monotonic()
            try:
                url = (
                    "https://www.bing.com/news/search?format=rss&setlang=en-us&q="
                    + quote_plus(spec.keyword_query)
                )
                status, _, raw = _http_get(url, headers=rss_headers, timeout=(4.5, 7.5))
                ms = int((time.monotonic() - t0) * 1000)
                if status >= 400:
                    _record_probe(name, status, ms, f"HTTP {status}")
                    return idx, []
                _record_probe(name, status, ms)
                parsed = _parse_rss_items(raw, strip_bing_click=True)
                return idx, [
                    {"title": it["title"], "link": it["link"], "excerpt": it["summary"]}
                    for it in parsed[:5]
                ]
            except Exception as exc:
                _record_probe(name, None, int((time.monotonic() - t0) * 1000), type(exc).__name__)
                return idx, []

        with ThreadPoolExecutor(max_workers=3) as pool:
            for idx, hits in pool.map(query_one, picked_indices):
                for item in hits:
                    _add_candidate(item, name, idx)

        st = provider_stats[name]
        if st["urls_found"] > 0:
            st["status"] = "ok"
            st["reason"] = f"HTTP 200 · новостных URL: {st['urls_found']}"
        elif any(c in (403, 429) for c in st["http_codes"]):
            st["status"] = "blocked"
        elif 200 in st["http_codes"]:
            st["status"] = "empty"
            st["reason"] = "HTTP 200 · новостные совпадения не найдены"
        elif st["reason"]:
            st["status"] = "error"
        else:
            st["status"] = "empty"
            st["reason"] = "HTTP 200 · новостные совпадения не найдены"

    def run_google_news_rss() -> None:
        name = "Google News RSS"
        picked_indices = _select_indices(len(specs), min(6, len(specs)))
        raw_leads: list[tuple[int, dict[str, str]]] = []
        seen_headlines: set[str] = set()

        # Google News RSS body-fragment searches often miss a story that is indexed
        # under its headline. Search the pasted headline independently first.
        headline_phrase = _extract_headline_search_phrase(article_text)
        if headline_phrase:
            for headline_query in (f'"{headline_phrase}"', headline_phrase):
                if time.monotonic() > hard_deadline - 25:
                    break
                t_head = time.monotonic()
                try:
                    headline_url = (
                        "https://news.google.com/rss/search?hl=en&gl=US&ceid=US:en&q="
                        + quote_plus(headline_query)
                    )
                    h_status, _, h_raw = _http_get(
                        headline_url, headers=rss_headers, timeout=(4.5, 7.5)
                    )
                    _record_probe(
                        name, h_status,
                        int((time.monotonic() - t_head) * 1000),
                        f"HTTP {h_status}" if h_status >= 400 else "",
                    )
                    if h_status < 400:
                        for entry in _parse_rss_items(h_raw, strip_bing_click=False)[:6]:
                            key = entry["title"].lower()
                            if key not in seen_headlines:
                                seen_headlines.add(key)
                                raw_leads.append((0, entry))
                except Exception as exc:
                    _record_probe(
                        name, None, int((time.monotonic() - t_head) * 1000),
                        type(exc).__name__,
                    )

        # Google's News tab is a separate retrieval path from RSS. Try it for
        # the pasted headline so stories indexed in Search are not missed by RSS.
        if headline_phrase and time.monotonic() < hard_deadline - 25:
            t_html = time.monotonic()
            try:
                html_url = (
                    "https://www.google.com/search?tbm=nws&hl=en&gl=US&q="
                    + quote_plus(f'"{headline_phrase}"')
                )
                html_status, html_body, _ = _http_get(
                    html_url, headers=browser_headers, timeout=(4.5, 8.0)
                )
                html_block = _detect_block_reason(html_status, html_body)
                html_hits = (
                    _parse_google_news_html_results(html_body)
                    if html_status < 400 and not html_block else []
                )
                _record_probe(
                    name, html_status,
                    int((time.monotonic() - t_html) * 1000),
                    html_block or (
                        f"Google News Search HTML: {len(html_hits)} URL"
                        if html_status < 400 else f"HTTP {html_status}"
                    ),
                )
                for item in html_hits[:8]:
                    _add_candidate(item, name, 0)
            except Exception as exc:
                _record_probe(
                    name, None, int((time.monotonic() - t_html) * 1000),
                    type(exc).__name__,
                )

        def query_one(idx: int) -> tuple[int, list[dict[str, str]]]:
            if time.monotonic() > hard_deadline - 25:
                return idx, []
            spec = specs[idx]
            t0 = time.monotonic()
            try:
                q = f'"{spec.exact_phrase}"'
                url = "https://news.google.com/rss/search?hl=en&gl=US&ceid=US:en&q=" + quote_plus(q)
                status, _, raw = _http_get(url, headers=rss_headers, timeout=(4.5, 7.5))
                ms = int((time.monotonic() - t0) * 1000)
                if status >= 400:
                    _record_probe(name, status, ms, f"HTTP {status}")
                    return idx, []
                _record_probe(name, status, ms)
                parsed = _parse_rss_items(raw, strip_bing_click=False)
                if not parsed and spec.keyword_query:
                    t1 = time.monotonic()
                    url2 = "https://news.google.com/rss/search?hl=en&gl=US&ceid=US:en&q=" + quote_plus(spec.keyword_query)
                    st2, _, raw2 = _http_get(url2, headers=rss_headers, timeout=(4.5, 7.5))
                    _record_probe(name, st2, int((time.monotonic() - t1) * 1000))
                    if st2 < 400:
                        parsed = _parse_rss_items(raw2, strip_bing_click=False)
                return idx, parsed[:4]
            except Exception as exc:
                _record_probe(name, None, int((time.monotonic() - t0) * 1000), type(exc).__name__)
                return idx, []

        with ThreadPoolExecutor(max_workers=2) as pool:
            for idx, entries in pool.map(query_one, picked_indices):
                for entry in entries:
                    h_key = entry["title"].lower()
                    if h_key not in seen_headlines:
                        seen_headlines.add(h_key)
                        raw_leads.append((idx, entry))

        batchexecute_blocked = False
        unresolved_leads: list[tuple[int, dict[str, str]]] = []
        for idx, entry in raw_leads[:8]:
            if not batchexecute_blocked:
                resolved, err = _resolve_google_news_via_batchexecute(entry["link"])
                if resolved:
                    _add_candidate(
                        {"title": entry["title"], "link": resolved, "excerpt": entry["summary"]},
                        name,
                        idx,
                    )
                    continue
                if "429" in err:
                    batchexecute_blocked = True
            unresolved_leads.append((idx, entry))

        for idx, entry in unresolved_leads[:6]:
            if time.monotonic() > hard_deadline - 25:
                break
            src_dom = normalize_domain(urlparse(entry.get("source_url") or "").hostname or "")
            headline = entry["title"].rsplit(" - ", 1)[0].strip()
            h_words = " ".join(re.findall(r"[A-Za-z0-9]{3,}", headline)[:6])
            if not h_words:
                continue
            lookup_q = f"site:{src_dom} {h_words}" if src_dom else h_words
            try:
                st_s, body_s, _ = _http_get(
                    "https://search.seznam.cz/?q=" + quote_plus(lookup_q),
                    headers=browser_headers,
                    timeout=(4.0, 7.0),
                )
                if st_s == 200 and not _detect_block_reason(st_s, body_s):
                    hits = _parse_seznam_results(body_s)
                    if hits:
                        _add_candidate(hits[0], name, idx)
            except Exception:
                continue

        st = provider_stats[name]
        if st["urls_found"] > 0:
            st["status"] = "ok"
            if batchexecute_blocked:
                st["reason"] = f"HTTP 200 · URL: {st['urls_found']} (через доменный поиск при HTTP 429 batchexecute)"
            else:
                st["reason"] = f"HTTP 200 · найдено и раскрыто URL: {st['urls_found']}"
        elif raw_leads and batchexecute_blocked:
            st["status"] = "blocked"
            st["reason"] = "RSS HTTP 200, но редиректы Google News (batchexecute) отклонены HTTP 429"
        elif 200 in st["http_codes"]:
            st["status"] = "empty"
            st["reason"] = "HTTP 200 · новостные совпадения не найдены"
        elif st["reason"]:
            st["status"] = "error"
        else:
            st["status"] = "empty"
            st["reason"] = "HTTP 200 · новостные совпадения не найдены"

    def run_wikipedia() -> None:
        name = "Wikipedia API"
        picked_indices = _select_indices(len(specs), min(5, len(specs)))

        def query_one(idx: int) -> tuple[int, list[dict[str, str]]]:
            if time.monotonic() > hard_deadline - 25:
                return idx, []
            spec = specs[idx]
            t0 = time.monotonic()
            try:
                url = (
                    "https://en.wikipedia.org/w/api.php?action=query&list=search&format=json"
                    "&srlimit=5&srsearch=" + quote_plus(spec.keyword_query)
                )
                status, body, _ = _http_get(url, headers=wiki_headers, timeout=(4.5, 7.5))
                ms = int((time.monotonic() - t0) * 1000)
                if status >= 400:
                    _record_probe(name, status, ms, f"HTTP {status}")
                    return idx, []
                _record_probe(name, status, ms)
                data = json.loads(body)
                hits = data.get("query", {}).get("search", []) or []
                out = []
                for h in hits[:3]:
                    title = str(h.get("title") or "").strip()
                    if not title:
                        continue
                    slug = quote_plus(title.replace(" ", "_"), safe="_()")
                    out.append({
                        "title": f"{title} — Wikipedia",
                        "link": f"https://en.wikipedia.org/wiki/{slug}",
                        "excerpt": clean_inline_text(h.get("snippet") or "", 360),
                    })
                return idx, out
            except Exception as exc:
                _record_probe(name, None, int((time.monotonic() - t0) * 1000), type(exc).__name__)
                return idx, []

        with ThreadPoolExecutor(max_workers=2) as pool:
            for idx, hits in pool.map(query_one, picked_indices):
                for item in hits:
                    _add_candidate(item, name, idx)

        st = provider_stats[name]
        if st["urls_found"] > 0:
            st["status"] = "ok"
            st["reason"] = f"HTTP 200 · статей Wikipedia: {st['urls_found']}"
        elif any(c in (403, 429) for c in st["http_codes"]):
            st["status"] = "blocked"
        elif 200 in st["http_codes"]:
            st["status"] = "empty"
            st["reason"] = "HTTP 200 · совпадений в Wikipedia не найдено"
        elif st["reason"]:
            st["status"] = "error"
        else:
            st["status"] = "empty"
            st["reason"] = "HTTP 200 · совпадений в Wikipedia не найдено"

    def run_bing_web_probe() -> None:
        name = "Bing Web HTML"
        picked_indices = _select_indices(len(specs), min(6, len(specs)))
        if not picked_indices:
            return
        first_idx = picked_indices[0]
        t0 = time.monotonic()
        try:
            url = (
                "https://www.bing.com/search?setlang=en&cc=US&q="
                + quote_plus(f'"{specs[first_idx].exact_phrase}"')
            )
            status, body, _ = _http_get(url, headers=browser_headers, timeout=(4.5, 8.5))
            ms = int((time.monotonic() - t0) * 1000)
            blk = _detect_block_reason(status, body)
            hits = _parse_bing_html_results(body) if not blk else []
            # If exact quoted probe returned 0, try keyword probe once before concluding Bing is blocked
            if not blk and not hits and specs[first_idx].keyword_query:
                _record_probe(name, status, ms)
                t0b = time.monotonic()
                url_kw = (
                    "https://www.bing.com/search?setlang=en&cc=US&q="
                    + quote_plus(specs[first_idx].keyword_query)
                )
                status, body, _ = _http_get(url_kw, headers=browser_headers, timeout=(4.5, 8.5))
                ms = int((time.monotonic() - t0b) * 1000)
                blk = _detect_block_reason(status, body)
                hits = _parse_bing_html_results(body) if not blk else []
            if blk:
                _record_probe(name, status, ms, blk)
                provider_stats[name]["status"] = "blocked"
                return
            if not hits:
                _record_probe(name, status, ms, "HTTP 200 · пустая выдача или JS-проверка (0 b_algo)")
                provider_stats[name]["status"] = "blocked"
                return
            _record_probe(name, status, ms)
            for item in hits[:6]:
                _add_candidate(item, name, first_idx)
        except Exception as exc:
            _record_probe(name, None, int((time.monotonic() - t0) * 1000), type(exc).__name__)
            provider_stats[name]["status"] = "error"
            return

        for idx in picked_indices[1:]:
            if time.monotonic() > hard_deadline - 25:
                break
            t1 = time.monotonic()
            try:
                q_str = f'"{specs[idx].exact_phrase}"'
                url = "https://www.bing.com/search?setlang=en&cc=US&q=" + quote_plus(q_str)
                status, body, _ = _http_get(url, headers=browser_headers, timeout=(4.5, 8.5))
                ms = int((time.monotonic() - t1) * 1000)
                if _detect_block_reason(status, body):
                    _record_probe(name, status, ms, "Прервано: обнаружена блокировка Bing при повторном запросе")
                    break
                _record_probe(name, status, ms)
                hits_more = _parse_bing_html_results(body)
                if not hits_more and specs[idx].keyword_query:
                    t1b = time.monotonic()
                    url_kw = "https://www.bing.com/search?setlang=en&cc=US&q=" + quote_plus(specs[idx].keyword_query)
                    st_kw, body_kw, _ = _http_get(url_kw, headers=browser_headers, timeout=(4.5, 8.5))
                    _record_probe(name, st_kw, int((time.monotonic() - t1b) * 1000))
                    if not _detect_block_reason(st_kw, body_kw):
                        hits_more = _parse_bing_html_results(body_kw)
                for item in hits_more[:6]:
                    _add_candidate(item, name, idx)
            except Exception:
                break

        st = provider_stats[name]
        st["status"] = "ok" if st["urls_found"] > 0 else "empty"
        st["reason"] = f"HTTP 200 · найдено URL (ck/a раскрыто): {st['urls_found']}"

    def run_ddg_probe() -> None:
        name = "DuckDuckGo HTML"
        picked_indices = _select_indices(len(specs), min(4, len(specs)))
        if not picked_indices:
            return
        first_idx = picked_indices[0]
        t0 = time.monotonic()
        try:
            url = "https://html.duckduckgo.com/html/?q=" + quote_plus(f'"{specs[first_idx].exact_phrase}"')
            status, body, _ = _http_get(url, headers=browser_headers, timeout=(4.0, 7.0))
            ms = int((time.monotonic() - t0) * 1000)
            blk = _detect_block_reason(status, body)
            if blk:
                _record_probe(name, status, ms, blk)
                provider_stats[name]["status"] = "blocked"
                return
            hits = _parse_ddg_html_results(body)
            _record_probe(name, status, ms)
            if not hits:
                provider_stats[name]["status"] = "empty"
                provider_stats[name]["reason"] = f"HTTP {status} · нет результатов (.result__a)"
                return
            for item in hits[:5]:
                _add_candidate(item, name, first_idx)
        except Exception as exc:
            _record_probe(name, None, int((time.monotonic() - t0) * 1000), type(exc).__name__)
            provider_stats[name]["status"] = "error"
            return

        for idx in picked_indices[1:]:
            if time.monotonic() > hard_deadline - 25:
                break
            t1 = time.monotonic()
            try:
                url = "https://html.duckduckgo.com/html/?q=" + quote_plus(f'"{specs[idx].exact_phrase}"')
                status, body, _ = _http_get(url, headers=browser_headers, timeout=(4.0, 7.0))
                if _detect_block_reason(status, body):
                    break
                _record_probe(name, status, int((time.monotonic() - t1) * 1000))
                for item in _parse_ddg_html_results(body)[:5]:
                    _add_candidate(item, name, idx)
            except Exception:
                break
        st = provider_stats[name]
        st["status"] = "ok" if st["urls_found"] > 0 else "empty"
        st["reason"] = f"HTTP 200 · найдено URL: {st['urls_found']}"

    # Execute all search providers in parallel
    with ThreadPoolExecutor(max_workers=6) as pool:
        provider_futs = [
            pool.submit(run_seznam),
            pool.submit(run_bing_web_probe),
            pool.submit(run_bing_news_rss),
            pool.submit(run_google_news_rss),
            pool.submit(run_wikipedia),
            pool.submit(run_ddg_probe),
        ]
        for f in as_completed(provider_futs):
            try:
                f.result()
            except Exception:
                pass

    # Rank candidates before downloading
    ranked_candidates = list(candidates_map.values())
    for cand in ranked_candidates:
        snip_tokens = set(tokenize_content_words(f"{cand['title']} {cand['excerpt']}"))
        tok_overlap = len(article_tokens & snip_tokens)
        cand["_rank_score"] = (
            len(cand["providers"]) * 4.0
            + len(cand["query_hits"]) * 3.0
            + min(tok_overlap, 15) * 0.5
        )
    ranked_candidates.sort(key=lambda c: -c["_rank_score"])

    primary_batch = _select_candidates_for_fetch(ranked_candidates, limit=36, per_provider_quota=5)
    selected_links = {c["link"] for c in primary_batch}
    reserve_batch = [c for c in ranked_candidates if c["link"] not in selected_links]

    checked_items: list[dict] = []
    fetch_failures: list[str] = []

    def compare_candidate(cand: dict) -> dict:
        page_text, fetch_err = fetch_page_fn(cand["link"])
        if page_text and is_bot_wall_page(page_text):
            page_text = ""
            fetch_err = "Страница вернула защиту от ботов / CAPTCHA."
        valid_page = bool(page_text and len(page_text.strip()) >= 180)
        if valid_page:
            sim_pct, matched_count, matched_set = text_similarity_details(article_text, page_text, size=5)
            matched_excerpt = extract_best_matching_fragment(article_text, page_text, max_len=360)
        else:
            sim_pct, matched_count, matched_set = 0, 0, set()
            matched_excerpt = ""

        for pname in cand["providers"]:
            if valid_page:
                provider_stats[pname]["pages_fetched"] += 1
            else:
                provider_stats[pname]["pages_failed"] += 1

        return {
            "title": cand["title"],
            "link": cand["link"],
            "domain": cand["domain"],
            "similarity": sim_pct,
            "matched_shingles_count": matched_count,
            "matched_shingles": matched_set,
            "excerpt": matched_excerpt,
            "page_checked": valid_page,
            "fetch_error": "" if valid_page else (fetch_err or "Не удалось извлечь текст страницы."),
            "providers": sorted(cand["providers"]),
        }

    def _run_fetch_batch(batch: list[dict]) -> None:
        if not batch:
            return
        pool = ThreadPoolExecutor(max_workers=10)
        pending = {pool.submit(compare_candidate, cand): cand for cand in batch}
        try:
            while pending:
                remaining = hard_deadline - time.monotonic()
                if remaining <= 0:
                    for fut, cand in pending.items():
                        fut.cancel()
                        for pname in cand["providers"]:
                            provider_stats[pname]["pages_failed"] += 1
                        if len(fetch_failures) < 10:
                            fetch_failures.append(f"{cand['domain']}: Превышено общее время проверки")
                    break
                done, not_done = wait(pending.keys(), timeout=min(remaining, 10.0), return_when=FIRST_COMPLETED)
                if not done:
                    continue
                for fut in done:
                    cand = pending.pop(fut)
                    try:
                        res_item = fut.result()
                        checked_items.append(res_item)
                        if not res_item["page_checked"] and len(fetch_failures) < 10:
                            fetch_failures.append(f"{res_item['domain']}: {res_item['fetch_error']}")
                    except Exception as exc:
                        for pname in cand["providers"]:
                            provider_stats[pname]["pages_failed"] += 1
                        if len(fetch_failures) < 10:
                            fetch_failures.append(f"{cand['domain']}: {str(exc)[:120]}")
        finally:
            pool.shutdown(wait=False)

    _run_fetch_batch(primary_batch)

    # Rescue batch if many initial pages failed/blocked and we still have spare time + candidates
    valid_so_far = sum(1 for it in checked_items if it["page_checked"])
    if valid_so_far < 24 and reserve_batch and (hard_deadline - time.monotonic()) > 12.0:
        _run_fetch_batch(reserve_batch[:10])

    full_pages = [it for it in checked_items if it["page_checked"]]
    failed_pages = [it for it in checked_items if not it["page_checked"]]

    matches = [
        it for it in full_pages
        if (it["matched_shingles_count"] >= 2 and it["similarity"] >= 3)
        or (it["matched_shingles_count"] >= 6 and it["similarity"] >= 1)
    ]
    matches.sort(key=lambda it: (-it["similarity"], -it["matched_shingles_count"]))
    matches = matches[:20]

    # Deduplicated union STRICTLY across confirmed matching pages
    matched_union: set[str] = set()
    for it in matches:
        matched_union.update(it["matched_shingles"])
    for it in full_pages:
        it.pop("matched_shingles", None)

    if full_pages:
        if article_shingles and matched_union:
            combined_overlap = min(100, round(100 * len(matched_union) / len(article_shingles)))
            if combined_overlap == 0 and matches:
                combined_overlap = 1
        else:
            combined_overlap = 0
        uniqueness = max(0, min(100, 100 - combined_overlap))
        note = (
            "Процент уникальности рассчитан строго по реально загруженным и проверенным страницам "
            "(нормализованное сравнение 5-word shingles с дедуплицированным объединением совпадений из нескольких источников). "
            "Поисковые сниппеты и недоступные страницы не участвуют в расчёте."
        )
    else:
        combined_overlap = None
        uniqueness = None
        if checked_items:
            note = (
                "Поисковые системы нашли страницы-кандидаты, но ни одну из них не удалось скачать или прочитать "
                "(защита от ботов, paywall или таймаут). Процент уникальности не рассчитан."
            )
        else:
            note = (
                "Поисковые каналы не вернули доступных URL по выбранным фрагментам. "
                "Процент уникальности не рассчитан; проверьте диагностику поисковых источников ниже."
            )

    diagnostics = []
    total_queries_sent = 0
    sources_working = 0
    sources_blocked = 0
    for name in PROVIDER_ORDER:
        st = provider_stats[name]
        lats = st["latencies_ms"]
        avg_ms = round(sum(lats) / len(lats)) if lats else 0
        codes_str = ", ".join(str(c) for c in st["http_codes"]) if st["http_codes"] else "—"
        total_queries_sent += st["queries_sent"]
        if st["status"] == "ok":
            sources_working += 1
        elif st["status"] == "blocked":
            sources_blocked += 1
        diagnostics.append({
            "provider": name,
            "status": st["status"],
            "status_label": _provider_status_ru(st["status"]),
            "http_codes": codes_str,
            "queries_sent": st["queries_sent"],
            "urls_found": st["urls_found"],
            "pages_fetched": st["pages_fetched"],
            "pages_failed": st["pages_failed"],
            "avg_ms": avg_ms,
            "reason": st["reason"] or "—",
        })

    elapsed_seconds = round(time.monotonic() - t_start, 2)
    return {
        "uniqueness": uniqueness,
        "combined_overlap": combined_overlap,
        "checked_sources": len(full_pages),
        "failed_sources": len(failed_pages),
        "total_urls_found": len(candidates_map),
        "total_queries_sent": total_queries_sent,
        "sources_total": len(PROVIDER_ORDER),
        "sources_working": sources_working,
        "sources_blocked": sources_blocked,
        "matches": matches,
        "queries": len(specs),
        "elapsed_seconds": elapsed_seconds,
        "diagnostics": diagnostics,
        "fetch_failures": fetch_failures,
        "note": note,
    }