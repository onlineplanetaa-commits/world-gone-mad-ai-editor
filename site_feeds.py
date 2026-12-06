"""Direct per-publisher article lists for the Sites section.

This is separate from the general discovery/search pipeline: no topic keyword
filtering is applied to a publisher's own latest-articles feed.
"""
from datetime import datetime, timezone
from threading import RLock
from urllib.parse import urlparse, urljoin
import html
import re
import time

import feedparser
import requests
from bs4 import BeautifulSoup

SITE_GROUPS = [
    {"title": "UFO / UAP sightings", "sites": [
        {"id":"uap-globe","name":"UAP Globe","domain":"uapglobe.com","home":"https://uapglobe.com","description":"Recent UAP reports and sightings","kind":"html","url":"https://uapglobe.com/recent"},
        {"id":"ufo-sighting-report","name":"UFO Sighting Report","domain":"ufosighting.report","home":"https://ufosighting.report/","description":"Sightings archive and new reports","kind":"rss","url":"https://ufosighting.report/feed.xml"},
        {"id":"ufoindex","name":"UFOIndex","domain":"ufoindex.com","home":"https://www.ufoindex.com","description":"UFO sighting index and reports","kind":"html","url":"https://www.ufoindex.com"},
        {"id":"ufo-sightings-daily","name":"UFO Sightings Daily","domain":"ufosightingsdaily.com","home":"https://www.ufosightingsdaily.com/","description":"UFO reports, photos and videos","kind":"rss","url":"https://www.ufosightingsdaily.com/feeds/posts/default?alt=rss&max-results=100"},
    ]},
    {"title": "Paranormal and unexplained", "sites": [
        {"id":"unexplained-mysteries","name":"Unexplained Mysteries","domain":"unexplained-mysteries.com","home":"https://www.unexplained-mysteries.com/","description":"Paranormal, mysteries and strange events","kind":"rss","url":"https://www.unexplained-mysteries.com/news/umnews.xml"},
        {"id":"mysterious-universe","name":"Mysterious Universe","domain":"mysteriousuniverse.org","home":"https://mysteriousuniverse.org/","description":"Paranormal reports and unexplained phenomena","kind":"html","url":"https://mysteriousuniverse.org/"},
        {"id":"the-anomalist","name":"The Anomalist","domain":"anomalist.com","home":"https://www.anomalist.com/","description":"Daily anomalous and unexplained news","kind":"html","url":"https://www.anomalist.com/"},
        {"id":"paranormal-news","name":"Paranormal Daily","domain":"paranormal.greenrobot.com","home":"https://paranormal.greenrobot.com/","description":"Ghost, haunting, cryptid and folklore headlines","kind":"rss","url":"https://paranormal.greenrobot.com/news/rss"},
    ]},
    {"title": "Strange news, curiosities and videos", "sites": [
        {"id":"oddity-central","name":"Oddity Central","domain":"odditycentral.com","home":"https://www.odditycentral.com/","description":"Unusual people, events and curiosities","kind":"html","url":"https://www.odditycentral.com/"},
        {"id":"upi-odd-news","name":"UPI Odd News","domain":"upi.com","home":"https://www.upi.com/Odd_News/","description":"Unusual and curious news from around the world","kind":"rss","url":"https://rss.upi.com/news/odd_news.rss"},
        {"id":"laughing-squid","name":"Laughing Squid","domain":"laughingsquid.com","home":"https://laughingsquid.com/","description":"Unusual art, culture, science and videos","kind":"rss","url":"https://laughingsquid.com/feed/"},
    ]},
]
_SITE_LOOKUP = {s["id"]: s for g in SITE_GROUPS for s in g["sites"]}
_CACHE = {}
_LOCK = RLock()
_CACHE_TTL = 600
_HEADERS = {"User-Agent":"Mozilla/5.0 (compatible; WorldGoneMadSites/1.0)", "Accept":"application/rss+xml, application/atom+xml, application/xml, text/html;q=0.9, */*;q=0.8"}

def get_site_catalog():
    return SITE_GROUPS

def _clean(value, limit=500):
    value = BeautifulSoup(str(value or ""), "html.parser").get_text(" ", strip=True)
    return re.sub(r"\s+", " ", html.unescape(value)).strip()[:limit]

def _fetch(site):
    response = requests.get(site["url"], headers=_HEADERS, timeout=(5, 12))
    response.raise_for_status()
    content = response.content[:2500000]
    if site["kind"] == "rss":
        parsed = feedparser.parse(content)
        items = []
        for entry in parsed.entries[:60]:
            title = _clean(entry.get("title"), 300)
            link = str(entry.get("link") or "").strip()
            if not title or not link or urlparse(link).scheme not in ("http","https"):
                continue
            stamp = entry.get("published") or entry.get("updated") or ""
            summary = _clean(entry.get("summary") or entry.get("description"), 420)
            items.append({"title":title,"link":link,"published":stamp,"summary":summary})
        return items
    soup = BeautifulSoup(content, "html.parser")
    # Publisher-specific HTML layouts.
    if site["id"] == "oddity-central":
        items, seen_links = [], set()
        # Story cards on the current homepage are plain linked elements rather
        # than h2/h3/h4 headings. Match the site's category/story URL pattern.
        for a in soup.find_all("a", href=True):
            link = urljoin(site["home"], a.get("href", "").strip())
            parsed_url = urlparse(link)
            if parsed_url.netloc.lower() not in ("odditycentral.com", "www.odditycentral.com"):
                continue
            # Current article URLs look like /animals/story-title-xxxx.html.
            if not re.match(r"^/[a-z0-9-]+/[^/?#]+\.html$", parsed_url.path, re.I):
                continue
            if link in seen_links:
                continue
            title = _clean(a.get_text(" ", strip=True), 300)
            if not title or len(title) < 12:
                continue
            seen_links.add(link)
            card = a
            for parent in a.parents:
                if getattr(parent, "name", None) in ("article", "li", "div", "section"):
                    card = parent
                    if parent.find("time") or parent.find("p"):
                        break
            time_node = card.find("time")
            published = (time_node.get("datetime") or time_node.get_text(" ", strip=True)) if time_node else ""
            desc = card.find("p")
            summary = _clean(desc.get_text(" ", strip=True), 420) if desc else ""
            items.append({"title":title,"link":link,"published":published,"summary":summary})
            if len(items) >= 40:
                break
        return items
    if site["id"] == "mysterious-universe":
        items = []
        for heading in soup.find_all(["h2", "h3", "h4"]):
            a = heading.find("a", href=True)
            if not a:
                continue
            title = _clean(a.get_text(" ", strip=True), 300)
            link = urljoin(site["home"], a.get("href", ""))
            if not title or len(title) < 8 or urlparse(link).netloc.lower() not in ("mysteriousuniverse.org", "www.mysteriousuniverse.org"):
                continue
            card = heading
            for parent in heading.parents:
                if getattr(parent, "name", None) in ("article", "li", "div"):
                    card = parent
                    if parent.find("time") or parent.find("p"):
                        break
            time_node = card.find("time")
            published = (time_node.get("datetime") or time_node.get_text(" ", strip=True)) if time_node else ""
            if not published:
                text = _clean(card.get_text(" ", strip=True), 700)
                date_match = re.search(r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2},?\s+\d{4}", text)
                published = date_match.group(0) if date_match else ""
            desc = card.find("p")
            summary = _clean(desc.get_text(" ", strip=True), 420) if desc else ""
            items.append({"title":title,"link":link,"published":published,"summary":summary})
        # Homepage's Latest Articles block is already ordered newest first.
        unique, seen_links = [], set()
        for item in items:
            if item["link"] not in seen_links:
                seen_links.add(item["link"]); unique.append(item)
        return unique[:40]
    if site["id"] == "the-anomalist":
        items, seen_links = [], set()
        # The Anomalist publishes dated daily digests with outbound story links.
        # Ignore its long recommended-sites directory above the first dated digest.
        date_marker = soup.find(string=re.compile(r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2}"))
        if date_marker:
            for a in date_marker.find_all_next("a", href=True):
                label = _clean(a.get_text(" ", strip=True), 300)
                if not label or len(label) < 18:
                    continue
                link = urljoin(site["home"], a.get("href", ""))
                host = urlparse(link).netloc.lower()
                if not host or host.endswith("anomalist.com") or link in seen_links:
                    continue
                seen_links.add(link)
                items.append({"title":label,"link":link,"published":"","summary":""})
                if len(items) >= 40:
                    break
        return items
    # These two publishers render their latest reports as linked cards, not
    # semantic <article> elements. Their report URLs are stable identifiers.
    if site["id"] == "uap-globe":
        anchors = soup.select('a[href*="/cases/"]')
    elif site["id"] == "ufoindex":
        anchors = soup.select('a[href*="/report?report="], a[href*="/report/?report="]')
    else:
        candidates = soup.select("article, .post, .entry, .item, .card")
        anchors = []
        for node in candidates:
            a = node.find("a", href=True)
            if a:
                anchors.append(a)

    items, seen = [], set()
    for a in anchors:
        link = urljoin(site["home"].rstrip("/") + "/", a.get("href", "").strip())
        if link in seen or urlparse(link).scheme not in ("http", "https"):
            continue
        raw_text = _clean(a.get_text(" ", strip=True), 1200)
        if site["id"] == "ufoindex":
            # UFOIndex puts the entire report card inside one anchor. Do not
            # walk up to a shared grid <div>: that repeats the first report's
            # description for every card.
            if raw_text.lower().startswith("all reports") or "Every approved report, newest first" in raw_text:
                continue
            report = re.search(
                r"(.+?,\s*[A-Z]{2})\s*(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{1,2},\s+\d{4})\s*[·•]?\s*#(\d+)\s*(.*)",
                raw_text
            )
            if report:
                place, month, day_year, report_id, description = report.groups()
                title = _clean(place, 180) + " — " + month + " " + day_year
                published = month + " " + day_year
                summary = _clean(description, 420)
            else:
                # Keep a useful fallback only for genuine numbered report cards.
                number = re.search(r"#(\d+)", raw_text)
                if not number:
                    continue
                title = "UFO sighting #" + number.group(1)
                published = ""
                summary = _clean(raw_text[number.end():], 420)
        else:
            card = a
            for parent in a.parents:
                if getattr(parent, "name", None) in ("article", "li", "div"):
                    card = parent
                    if parent.find(["h1", "h2", "h3", "h4"]):
                        break
            heading = a.find(["h1", "h2", "h3", "h4"]) or card.find(["h1", "h2", "h3", "h4"])
            title = _clean(heading.get_text(" ", strip=True), 300) if heading else raw_text
            time_node = card.find("time")
            published = (time_node.get("datetime") or time_node.get_text(" ", strip=True)) if time_node else ""
            desc = card.find("p")
            summary = _clean(desc.get_text(" ", strip=True), 420) if desc else raw_text

        title = _clean(title, 300)
        if not title or len(title) < 8 or link in seen:
            continue
        seen.add(link)
        items.append({"title": title, "link": link, "published": _clean(published, 80), "summary": summary})
        if len(items) >= 40:
            break
    return items

def get_site_articles(site_id, force=False):
    site = _SITE_LOOKUP.get(site_id)
    if not site:
        return None, [], None, "Unknown site.", False
    now = time.time()
    with _LOCK:
        cached = _CACHE.get(site_id)
        if cached and not force and now - cached["fetched_at"] < _CACHE_TTL:
            return site, cached["articles"], cached["updated"], None, True
    try:
        articles = _fetch(site)
        updated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        with _LOCK:
            _CACHE[site_id] = {"articles":articles,"updated":updated,"fetched_at":now}
        return site, articles, updated, None if articles else "The source responded, but no article entries were detected.", False
    except Exception as exc:
        with _LOCK:
            old = _CACHE.get(site_id)
        if old:
            return site, old["articles"], old["updated"], "Could not refresh the source; showing the last saved list (" + type(exc).__name__ + ").", True
        return site, [], None, "Could not retrieve this source right now (" + type(exc).__name__ + ").", False
