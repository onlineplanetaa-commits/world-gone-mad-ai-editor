"""Dedicated irrelevant-content filter, ua-stena.info blocker, and topic relevance evaluator."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, unquote, urlparse

from sources_catalog import (
    is_excluded_domain,
    is_user_excluded_site,
    normalize_domain,
)

# URL path segments indicating non-article / commerce / tag / search / media-catalog pages
NON_ARTICLE_PATH_SEGMENTS = (
    "/shop/", "/shop", "/store/", "/store", "/product/", "/products/",
    "/dp/", "/gp/product/", "/merch/", "/merchandise/", "/clothing/",
    "/apparel/", "/shoes/", "/footwear/", "/cart", "/checkout",
    "/catalog/", "/catalogue/", "/buy/", "/deals/", "/coupons/",
    "/games/", "/video-games/", "/gaming/", "/steam/", "/apps/",
    "/music/", "/album/", "/albums/", "/track/", "/tracks/", "/artist/",
    "/playlist/", "/lyrics/", "/tickets/", "/events/", "/tours/",
    "/stocks/", "/stock/", "/quote/", "/quotes/", "/ticker/", "/etf/",
    "/finance/", "/jobs/", "/careers/", "/search", "/search/",
    "/tag/", "/tags/", "/topic/", "/topics/", "/category/", "/categories/",
    "/author/", "/authors/", "/archive/", "/page/", "/about", "/contact",
    "/privacy", "/terms", "/subscribe", "/newsletter", "/login", "/signup",
    "/sponsored/", "/advertorial/", "/partner-content/", "/tbc_blox_images/",
)

# Commerce, apparel, footwear, hardware, collectibles, and marketplace signals
COMMERCE_AND_PRODUCT_TERMS = (
    "sweatshirt", "crew sweatshirt", "hoodie", "t-shirt", "t shirt", "tee shirt",
    "tank top", "long sleeve", "clothing", "apparel", "merchandise", "merch",
    "shoes", "shoe", "sneakers", "running shoes", "boots", "slippers", "sandals",
    "socks", "crew socks", "hat", "beanie", "cap", "costume", "cosplay",
    "pajamas", "jacket", "leggings", "backpack", "tote bag", "mug", "poster",
    "sticker", "stickers", "iron-on patch", "embroidered patch", "keychain",
    "plush", "squishmallow", "figurine", "action figure", "scale figure",
    "collectible card", "trading card", "non-foil", "1st ed", "first edition",
    "ultra rare", "model train", "ho scale", "squeeze toy", "dog toy", "cat toy",
    "book light", "high bay", "led fixture", "led light", "non dimmable",
    "dimmable", "lumens", "130lm/w", "200w ", "120-277v", "appliance parts",
    "parts and accessories", "replacement part", "replacement parts", "spare part",
    "spare parts", "magnetron", "defrost timer", "burner head", "dryer belt",
    "thermo fuse", "surface element", "toggle switch", "door locks",
    "bathroom door locks", "patio door locks", "aquarium", "betta", "raincoat",
    "grips", "lock-on", "travel trailer", "ram 3500", "emf meter",
    "ghost hunting equipment", "paranormal equipment", "product tester",
    "buy now", "add to cart", "in stock", "free shipping", "sale price",
    "shop now", "for sale", "price & history", "product details", "product page",
    "new arrivals", "gift ideas", "gift guide", "luxury gifts", "holiday gifts", "christmas gifts", "best deals", "save %",
    "sku ", "model #", "part #", "item #", "price:", "$",
)

# Gaming, music, movie/TV catalogs, tours, jobs, finance, and spam signals
NON_EDITORIAL_NOISE_TERMS = (
    "gta 6", "gta vi", "grand theft auto", "video game", "videogame", "gaming",
    "gameplay", "playstation", "ps5", "ps4", "xbox", "nintendo", "steam game",
    "on steam", "game on steam", "fortnite", "minecraft", "call of duty",
    "game release", "gaming storyline", "game guide", "walkthrough",
    "game mod", "pc mod", "minecraft mod", "skyrim mod", "gta mod", "nexus mods",
    "dlc", "esports", "esports tournament", "grand final", "palutena", "dreamleague",
    "game merchandise", "gaming merch",
    "spotify", "soundcloud", "soundcloud track", "bandcamp", "apple music",
    "album", "vinyl", "reissue", "record label", "tracklist", "discography",
    "music video", "single release", "concert tour", "tour dates",
    "movie review", "film review", "book review", "theatre review", "theater review",
    "box office", "in theaters", "select theaters", "movie trailer", "film trailer",
    "tv series", "television series", "where to watch", "streaming on",
    "netflix", "hulu", "disney+", "episode guide", "cast and crew",
    "stage production", "theatre production", "theater production", "soundtrack",
    "audiobook", "audio book", "hörbuch", "bookstore", "bookseller", "book edition",
    "stock price", "stock quote", "call option", "put option", "ticker", "nasdaq",
    "nyse:", "earnings call", "quarterly earnings", "investor relations", " etf",
    "haunted trail", "haunted attraction", "haunted hayride", "escape room",
    "ghost tour", "witch tour", "walking tour", "history tour", "investigation tour",
    "tour tickets", "buy tickets", "tickets available", "eventbrite", "book now",
    "register now", "ghost hunt", "ghost hunting event", "haunted rooms america",
    "wild west wednesdays", "what's on", "whats on", "museum event",
    "job opening", "job listing", "job at", "career opportunity", "now hiring",
    "employment opportunity", "apply now", "university application",
    "sponsored content", "paid post", "partner content", "advertisement", "advertorial",
    "horoscope", "full moon calendar", "moon phases", "half marathon", "fun run",
    "snowshoe race", "running race", "penfriend", "pen pal", "watch online porn",
    "adult video", "xxx",
)

# Regex patterns for episode numbers, SKU codes, price tags, etc.
_EPISODE_RE = re.compile(r"\b(?:ep|episode)\s*#?\s*\d+\b", re.I)
_PRICE_RE = re.compile(r"(?:^|\s)(?:\$|£|€)\s?\d+(?:\.\d{2})?(?:\s|$)")
_SKU_RE = re.compile(r"\b(?:sku|asin|upc)\s*(?::|#|-|\s)\s*[a-z0-9]{5,}\b", re.I)

# Accidental keyword traps (phrases that contain "alien", "ghost", "ufo", etc. off-topic)
ACCIDENTAL_KEYWORD_TRAPS = {
    "UFOs & unexplained": (
        "invasive alien", "invasive species", "alien plant", "alien plants",
        "alien weed", "alien insect", "non-native alien",
        "illegal alien", "illegal aliens", "undocumented alien", "enemy alien",
        "alien enemies", "resident alien", "alienate", "alienated", "alienation",
        "ufo (band)", "ufo band", "ufo catcher", "ufo spinning", "ufo burger",
        "ufo grill", "ufo sled", "ufo led", "ufo high bay", "ufo lamp",
        "ufo ceiling light", "ufo shop light", "ufo night light", "ufo desk lamp",
    ),
    "Paranormal": (
        "ghost kitchen", "ghost kitchens", "ghosting", "ghosted", "ghost writer",
        "ghostwriter", "ghost town real estate", "ghost bike",
        "ghost pepper", "ghostface", "ghostbusters", "ghost of tsushima",
        "ghost of yotei", "holy ghost", "give up the ghost", "spirit airlines",
        "team spirit", "holiday spirit", "christmas spirit",
        "witch hunt", "witch-hunt", "political witch hunt",
    ),
    "Strange events & creatures": (
        "monster energy", "monster truck", "monster hunter", "cookie monster",
        "pocket monster", "creature comforts", "creature feature",
    ),
}

# Topic signal & context definitions for editorial verification
TOPIC_KEYWORDS = {
    "UFOs & unexplained": {
        "primary": (
            "ufo", "ufos", "uap", "uaps", "unidentified aerial", "unidentified anomalous",
            "unidentified flying", "flying saucer", "extraterrestrial", "non-human intelligence",
            "non-human", "nhi", "alien", "aliens", "alien encounter", "abduction", "roswell",
            "area 51", "aaro", "aatip", "aawsap", "immaculate constellation", "skywatcher",
            "sol foundation", "nuforc", "mufon", "majestic 12", "jal flight 1628",
            "drone swarm", "mystery drone", "mystery drones", "drone mystery",
            "unidentified drone", "unidentified drones", "unknown drone", "drone incursion",
            "crash retrieval", "transmedium", "tic tac", "tic-tac", "glowing orb",
            "metallic orb", "orb sighting", "sky sighting", "flying object", "aerial object",
            "aerial anomaly", "mysterious lights", "strange lights", "ufo disclosure",
            "uap disclosure", "alien disclosure", "ufo sighting", "uap sighting",
            "pentagon ufo", "pentagon uap", "declassified ufo", "declassified uap",
            "нло", "неопознанный объект", "неопознанный летающий", "странные огни",
        ),
        "editorial_context": (
            "uap", "ufo", "unidentified aerial", "unidentified anomalous", "unidentified flying",
            "flying object", "sighting", "sightings", "sighted", "pentagon", "congress",
            "lawmakers", "senate", "senator", "oversight", "hearing", "whistleblower",
            "declassified", "classified", "foia", "disclosure", "radar", "sonar", "flir",
            "pilot", "pilots", "airspace", "airport", "nuclear", "military", "navy",
            "air force", "dod", "dia", "cia", "faa", "norad", "usaf", "raf", "mod",
            "witness", "witnesses", "footage", "video", "photos", "orb", "craft", "object",
            "phenomenon", "phenomena", "anomaly", "investigation", "report", "records",
            "files", "documents", "researchers", "scientists", "nasa", "aaro", "nuforc",
            "mufon", "symposium", "study", "encounter", "spotted", "filmed", "captured",
            "lights in the sky", "mysterious lights", "strange lights", "mystery",
        ),
    },
    "Paranormal": {
        "primary": (
            "paranormal", "ghost", "ghosts", "haunting", "haunted", "poltergeist",
            "apparition", "supernatural", "specter", "spectre", "spirit", "shadow figure",
            "cryptid", "cryptids", "cryptozoology", "bigfoot", "sasquatch", "mothman",
            "chupacabra", "skinwalker", "werewolf", "dogman", "lake monster", "sea monster",
            "loch ness", "nessie", "demon", "exorcism", "possession", "unexplained encounter",
            "unexplained phenomena", "high strangeness", "fortean", "evp", "ouija",
            "near-death", "out-of-body", "sleep paralysis", "telepathy", "psychic",
            "paranormal investigation", "ghost ship",
            "паранорм", "призрак", "привидение", "полтергейст", "сверхъестеств", "криптид",
        ),
        "editorial_context": (
            "sighting", "sightings", "sighted", "investigation", "investigated",
            "investigators", "evidence", "footage", "photo", "camera", "cctv",
            "encounter", "reported", "report", "reports", "witness", "witnesses",
            "research", "study", "scientist", "researcher", "discovery", "folklore",
            "legend", "historical", "unexplained", "phenomenon", "phenomena",
            "archive", "case", "record", "museum", "castle", "mansion", "survey",
            "mystery", "mysterious", "bizarre", "strange",
        ),
    },
    "Strange events & creatures": {
        "primary": (
            "cryptid", "cryptids", "strange creature", "mysterious creature",
            "unusual creature", "unknown animal", "new species", "new marine species",
            "new deep-sea species", "new species of", "species discovered",
            "newly discovered species", "newly described", "sp. nov.",
            "deep sea creature", "deep-sea creature", "sea creature", "ocean creature",
            "sea monster", "lake monster", "humanoid",
            "humanoids", "bigfoot", "sasquatch", "wood ape", "skunk ape", "yeti",
            "thunderbird", "dogman", "mothman", "chupacabra", "nessie", "giant squid",
            "giant octopus", "oarfish", "weird animal", "unexplained event",
            "strange phenomenon", "high strangeness", "mystery boom", "skyquake",
            "ball lightning", "fireball", "meteor", "sinkhole", "anomaly",
            "rare animal", "rare creature", "bizarre creature", "unusual sighting",
            "creatures", "существо", "чудовище", "монстр", "криптид", "новый вид",
        ),
        "editorial_context": (
            "sighting", "discovered", "discovery", "described", "found",
            "washed ashore", "captured", "footage", "camera", "scientists",
            "researchers", "biologist", "marine", "wildlife", "expedition",
            "ocean", "deep-sea", "canyon", "investigation", "report", "reported",
            "witness", "study", "unusual", "rare", "mystery", "mysterious",
            "bizarre", "unexplained", "species", "taxonomy",
        ),
    },
    "Disasters & extreme events": {
        "primary": (
            "earthquake", "earthquakes", "tsunami", "volcano", "volcanic", "eruption",
            "lava", "caldera", "flood", "flooding", "flash flood", "wildfire", "bushfire",
            "hurricane", "typhoon", "cyclone", "tornado", "landslide", "mudslide",
            "avalanche", "sinkhole", "meteor", "fireball", "solar storm",
            "geomagnetic storm", "severe weather", "extreme weather", "disaster",
            "quake", "seismic", "tremor", "aftershock", "magnitude", "blizzard",
            "heatwave", "heat wave", "drought", "storm surge",
        ),
        "editorial_context": (
            "magnitude", "usgs", "gdacs", "noaa", "evacuated", "evacuation", "warning",
            "alert", "advisory", "damage", "destroyed", "victims", "emergency",
            "eruption", "ash", "storm", "impact", "struck", "hit", "authorities",
            "officials", "report", "observatory", "geological", "depth", "km",
            "region", "coast", "residents", "scientist", "climate", "weather",
        ),
    },
    "Wars & global events": {
        "primary": (
            "war", "conflict", "missile", "airstrike", "drone strike", "invasion",
            "ceasefire", "military", "frontline", "troops", "battlefield", "airspace",
            "air defense", "defense", "sanctions", "geopolitical", "artillery", "navy",
        ),
        "editorial_context": (
            "ministry", "officials", "forces", "strike", "attack", "reported", "security",
            "treaty", "negotiations", "pentagon", "nato", "un ", "command",
        ),
    },
    "Science & discoveries": {
        "primary": (
            "discovery", "discovered", "breakthrough", "astronomy", "astronomers",
            "astrophysics", "exoplanet", "black hole", "galaxy", "nebula", "cosmos",
            "nasa", "esa", "james webb", "jwst", "hubble", "telescope", "spacecraft",
            "rover", "asteroid", "comet", "interstellar", "new species", "fossil",
            "study finds", "researchers", "scientists", "quantum", "fusion", "archaeolog",
            "physics", "particle", "dna", "genome", "evolution", "planet", "moon", "mars",
        ),
        "editorial_context": (
            "study", "research", "journal", "published", "university", "observatory",
            "mission", "data", "evidence", "experiment", "team", "found", "scientists",
            "astronomers", "researchers", "space", "science",
        ),
    },
    "Mysteries & archaeology": {
        "primary": (
            "archaeology", "archaeological", "archaeologist", "archaeologists",
            "excavation", "excavated", "unearthed", "ancient", "tomb", "burial",
            "sarcophagus", "mummy", "ruins", "temple", "palace", "lost city",
            "artifact", "artefact", "shipwreck", "bronze age", "iron age", "stone age",
            "neolithic", "paleolithic", "mesolithic", "ice age", "prehistoric",
            "roman", "egyptian", "egypt", "pharaoh", "mayan", "aztec", "inca",
            "medieval", "viking", "celtic", "greek", "historical mystery",
            "ancient mystery", "megalith", "megalithic", "stonehenge", "pyramid",
            "inscription", "petroglyph", "geoglyph", "mosaic", "fresco", "hoard",
            "cemetery", "catacomb", "fossil", "skeleton",
        ),
        "editorial_context": (
            "archaeologists", "excavated", "discovered", "discovery", "unearthed",
            "century", "years old", "site", "museum", "researchers", "study",
            "heritage", "history", "historical", "artifacts", "remains", "found",
            "ancient", "analysis",
        ),
    },
}


def extract_embedded_target_url(url: str) -> str:
    """Inspect redirect/aggregator wrapper query params (e.g. url=, q=, u=) for hidden target hosts."""
    if not url:
        return ""
    try:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        for param in ("url", "u", "q", "target", "dest", "destination", "redirect"):
            for val in qs.get(param, []):
                decoded = unquote(val)
                if decoded.startswith(("http://", "https://")):
                    return decoded
    except Exception:
        pass
    return ""


def is_non_article_url(url: str) -> bool:
    """Return True if URL looks like a tag, category index, search page, shop, or media catalog."""
    if not url:
        return True
    try:
        parsed = urlparse(url)
    except Exception:
        return True
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return True

    path = (parsed.path or "").lower()
    if not path or path == "/":
        return True

    for seg in NON_ARTICLE_PATH_SEGMENTS:
        if seg == "/about":
            if path in ("/about", "/about/", "/about-us", "/about-us/"):
                return True
            continue
        if seg.endswith("/"):
            if seg in path:
                return True
        else:
            if path == seg or path.startswith(seg + "/") or path.endswith(seg):
                return True

    # Search query URLs (?s=..., ?q=..., ?search=...)
    qs = parse_qs(parsed.query.lower())
    if any(k in qs for k in ("s", "q", "search", "query", "keyword", "add-to-cart", "sku")):
        # Allow legitimate resolver URLs on news.google.com/articles/ or ?id=
        if "news.google.com" not in (parsed.hostname or "").lower() and "nuforc.org" not in (parsed.hostname or "").lower():
            return True

    return False


def _compile_term_patterns(terms: tuple[str, ...]) -> tuple[tuple[str, re.Pattern[str]], ...]:
    compiled = []
    for raw in terms:
        term = raw.strip()
        if not term or term == "$":
            continue
        escaped = re.escape(term)
        prefix = r"\b" if term[0].isalnum() else ""
        suffix = r"\b" if term[-1].isalnum() else ""
        compiled.append((term, re.compile(prefix + escaped + suffix, re.I)))
    return tuple(compiled)


_COMMERCE_PATTERNS = _compile_term_patterns(COMMERCE_AND_PRODUCT_TERMS)
_NOISE_PATTERNS = _compile_term_patterns(NON_EDITORIAL_NOISE_TERMS)


def has_commerce_or_noise_signals(
    *,
    title: str = "",
    summary: str = "",
    url: str = "",
    source_name: str = "",
    source_url: str = "",
) -> tuple[bool, str]:
    """Return (True, reason) if item is commercial, gaming, music, stock, ua-stena.info, or non-editorial noise."""
    # 1. Hard exclusion of ua-stena.info & non-editorial domains
    embedded_url = extract_embedded_target_url(url)
    for candidate in (url, source_url, embedded_url, source_name):
        if is_user_excluded_site(candidate):
            return True, "excluded_user_site"
    for candidate in (url, source_url, embedded_url):
        if candidate and is_excluded_domain(candidate):
            return True, "excluded_domain"

    # 2. Non-article URL structure (do not reject aggregator wrapper links before checking)
    host = normalize_domain(url)
    if host and host not in ("news.google.com", "bing.com") and is_non_article_url(url):
        return True, "non_article_url"

    title_l = (title or "").strip().lower()
    summary_l = (summary or "").strip().lower()
    source_l = (source_name or "").strip().lower()
    combined = f" {title_l} {summary_l} {source_l} "

    if not title_l or len(title_l) < 12:
        return True, "empty_or_short_title"

    # 3. Commerce / Product / Merch / Clothing / Shoes / Hardware (word-boundary aware)
    for term, pattern in _COMMERCE_PATTERNS:
        if pattern.search(combined):
            return True, f"commerce_term:{term}"

    if _PRICE_RE.search(title_l) and any(
        re.search(rf"\b{w}\b", combined)
        for w in ("size", "pack", "shirt", "shoe", "hoodie", "led", "shipping", "buy", "order", "cart", "gift", "gifts", "luxury")
    ):
        return True, "retail_price"
    if _SKU_RE.search(combined):
        return True, "sku_listing"

    # 4. Non-editorial noise (gaming, music, movies, tours, jobs, finance, sponsored)
    for term, pattern in _NOISE_PATTERNS:
        if pattern.search(combined):
            return True, f"noise_term:{term}"

    if _EPISODE_RE.search(title_l):
        return True, "podcast_or_tv_episode"

    # Reject obvious game / store publishers by name/host
    if any(re.search(rf"\b{tok}\b", source_l) for tok in ("games", "gaming", "soundcloud", "spotify", "etsy", "amazon", "walmart", "ebay", "ticketmaster")):
        return True, "non_editorial_publisher"

    return False, ""


def evaluate_topic_relevance(
    ui_topic: str,
    *,
    title: str = "",
    summary: str = "",
    url: str = "",
    from_thematic_section: bool = False,
    strict_source: bool = True,
) -> tuple[bool, float, str]:
    """Evaluate whether an article genuinely matches the requested UI topic.

    Returns (is_relevant, relevance_score_0_to_1, reason).
    """
    title_l = (title or "").lower()
    summary_l = (summary or "").lower()
    url_l = (url or "").lower()
    text = f"{title_l} {summary_l}"

    # Reject known accidental keyword traps unless strong counter-evidence exists
    traps = ACCIDENTAL_KEYWORD_TRAPS.get(ui_topic, ())
    for trap in traps:
        if _contains_keyword(text, trap):
            return False, 0.0, f"accidental_trap:{trap}"

    spec = TOPIC_KEYWORDS.get(ui_topic)
    if not spec:
        return True, 0.6, "default_topic"

    primary_terms = spec["primary"]
    context_terms = spec["editorial_context"]

    title_primary_hits = sum(1 for kw in primary_terms if _contains_keyword(title_l, kw))
    summary_primary_hits = sum(1 for kw in primary_terms if _contains_keyword(summary_l, kw))
    url_primary_hits = sum(1 for kw in primary_terms if len(kw) >= 3 and (kw.replace(" ", "-") in url_l or f"/{kw}/" in url_l))

    title_ctx_hits = sum(1 for kw in context_terms if _contains_keyword(title_l, kw))
    summary_ctx_hits = sum(1 for kw in context_terms if _contains_keyword(summary_l, kw))

    # Dedicated single-topic thematic sections already provide strong editorial context
    # when the article itself matches the requested topic in title, summary, or URL.
    if from_thematic_section and not strict_source:
        if title_primary_hits >= 1 or summary_primary_hits >= 1 or url_primary_hits >= 1:
            score = min(1.0, 0.68 + 0.14 * title_primary_hits + 0.05 * (title_ctx_hits + summary_ctx_hits))
            return True, score, "thematic_section_match"
        return False, 0.0, "no_topic_signal_in_multitopic_section"

    # General feeds, broad newsrooms, and fallback search require explicit topic + editorial context
    if title_primary_hits == 0 and summary_primary_hits == 0 and url_primary_hits == 0:
        return False, 0.0, "no_topic_signal"

    # Require headline/URL presence OR strong summary + editorial context
    if ui_topic in ("UFOs & unexplained", "Paranormal", "Strange events & creatures"):
        if title_primary_hits == 0 and url_primary_hits == 0 and (summary_primary_hits < 2 or (title_ctx_hits + summary_ctx_hits) == 0):
            return False, 0.0, "weak_accidental_mention"
        if (title_ctx_hits + summary_ctx_hits) == 0 and not from_thematic_section:
            return False, 0.0, "missing_editorial_context"

    score = 0.35
    score += min(0.40, title_primary_hits * 0.22)
    score += min(0.15, summary_primary_hits * 0.07)
    score += min(0.20, (title_ctx_hits * 0.10) + (summary_ctx_hits * 0.05))
    if url_primary_hits:
        score += 0.10
    if from_thematic_section:
        score += 0.12
    return True, min(1.0, score), "topic_verified"


def _contains_keyword(text: str, keyword: str) -> bool:
    """Boundary-aware substring check for short acronyms (ufo, uap, nhi, evp) and multi-word terms."""
    if not text or not keyword:
        return False
    if len(keyword) <= 4 and keyword.isascii() and keyword.isalnum():
        return bool(re.search(rf"\b{re.escape(keyword)}\b", text))
    return keyword in text
