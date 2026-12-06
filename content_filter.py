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
    "tundra 35", "hard cooler", "yeti cooler", "yeti rambler", "down to just", "% off", "black friday", "cyber monday",
    "cube 5x5", "speed cube", "speedcube", "14-pack", "12-pack", "6-pack", "foreo",
    "face mask", "cross stitch", "embroidery", "tattoo", "sweater", "pendant", "pendants",
    "necklace", "scolymia", "world wide corals", "coral frag",
    "decal", "decals", "watch", "watches", "coat", "maternity coat",
    "colour changing lamp", "color changing lamp", "ufo lamp", "lamp", "book cover", "book covers",
    "illustrations", "diy kit", "synth kit", "drum synth", "limited edition watch", "recraft",
    "new no tags", "no tags card", "fan creations", "3in decal", "3 in 1", "3-in-1", "uap-ac-shd",
    "card game", "the card game", "board game", "scenario pack", "expansion pack", "tabletop game",
    "discount code", "promo code", "sku ", "model #", "part #", "item #", "price:", "$",
)

# Gaming, music, movie/TV catalogs, tours, jobs, finance, and spam signals
NON_EDITORIAL_NOISE_TERMS = (
    "gta 6", "gta vi", "grand theft auto", "video game", "videogame", "gaming",
    "gameplay", "playstation", "ps5", "ps4", "xbox", "nintendo", "steam game",
    "on steam", "game on steam", "steam wishlist", "fortnite", "minecraft", "call of duty",
    "game release", "gaming storyline", "game guide", "walkthrough",
    "point-and-click", "photography adventure", "gamers who",
    "game mod", "pc mod", "minecraft mod", "skyrim mod", "gta mod", "nexus mods",
    "dlc", "esports", "esports tournament", "grand final", "palutena", "dreamleague",
    "game merchandise", "gaming merch", "asmodee",
    "spotify", "soundcloud", "soundcloud track", "bandcamp", "apple music", "podcast", "podcast episode",
    "album", "vinyl", "reissue", "record label", "tracklist", "discography",
    "eu distro", "us distro", "distro",
    "music video", "single release", "concert tour", "tour dates", "tribute to",
    "movie review", "film review", "book review", "theatre review", "theater review",
    "horror film", "horror films", "horror movie", "horror movies", "short film",
    "found footage", "film festival", "literature quiz", "trivia quiz",
    "paranormal activity", "time-travel adventure", "book launch", "author interview",
    "box office", "in theaters", "select theaters", "movie trailer", "film trailer",
    "tv series", "television series", "where to watch", "streaming on",
    "free tv shows", "free tv", "watch free", "stream free", "tubi",
    "netflix", "hulu", "disney+", "episode guide", "cast and crew",
    "stage production", "theatre production", "theater production", "soundtrack",
    "audiobook", "audio book", "hörbuch", "bookstore", "bookseller", "book edition",
    "stock price", "stock quote", "call option", "put option", "ticker", "nasdaq",
    "nyse:", "earnings call", "quarterly earnings", "investor relations", " etf",
    "haunted trail", "haunted attraction", "haunted hayride", "escape room",
    "ghost tour", "witch tour", "walking tour", "history tour", "investigation tour",
    "tour tickets", "buy tickets", "tickets available", "eventbrite", "book now",
    "register now", "ghost hunt", "ghost hunting event", "haunted rooms america",
    "ghost adventures", "us ghost adventures", "travel experiences", "talk and q&a",
    "wild west wednesdays", "what's on", "whats on", "museum event", "100th birthday",
    "alien-themed", "themed restaurant", "vegan restaurant",
    "job opening", "job listing", "job at", "sales manager at", "career opportunity", "now hiring",
    "employment opportunity", "apply now", "university application",
    "sponsored content", "paid post", "partner content", "advertisement", "advertorial",
    "horoscope", "full moon calendar", "moon phases", "half marathon", "fun run",
    "snowshoe race", "running race", "penfriend", "pen pal", "watch online porn",
    "adult video", "xxx", "video - fbi-uap-",
)

# Regex patterns for episode numbers, SKU codes, price tags, etc.
_EPISODE_RE = re.compile(r"\b(?:ep|episode)\s*#?\s*\d+\b|\bs\d{1,2}\s*[:x-]?\s*e\d{1,3}\b", re.I)
_PRICE_RE = re.compile(r"(?:^|\s)(?:\$|£|€)\s?\d+(?:\.\d{2})?(?:\s|$)")
_SKU_RE = re.compile(r"\b(?:sku|asin|upc)\s*(?::|#|-|\s)\s*[a-z0-9]{5,}\b", re.I)

# Accidental keyword traps (phrases that contain "alien", "ghost", "ufo", etc. off-topic)
ACCIDENTAL_KEYWORD_TRAPS = {
    "UFOs & unexplained": (
        "invasive alien", "invasive species", "alien plant", "alien plants",
        "alien weed", "alien insect", "non-native alien",
        "illegal alien", "illegal aliens", "undocumented alien", "enemy alien",
        "alien enemies", "resident alien", "alien smuggling", "unaccompanied alien",
        "alien child program", "deportation", "immigration fraud",
        "alienate", "alienated", "alienation", "alien-themed",
        "project hail mary", "alien language",
        "uap inc", "ufo (band)", "ufo band", "ufo catcher", "ufo spinning", "ufo burger",
        "ufo grill", "ufo sled", "ufo led", "ufo high bay", "ufo lamp",
        "ufo ceiling light", "ufo shop light", "ufo night light", "ufo desk lamp",
        "joint production with ukraine", "combat drone", "fpv drone", "military drone contract",
    ),
    "Paranormal": (
        "ghost kitchen", "ghost kitchens", "ghosting", "ghosted", "ghost writer",
        "ghostwriter", "ghost town real estate", "ghost bike",
        "ghost pepper", "ghostface", "ghostbusters", "ghost of tsushima",
        "ghost of yotei", "holy ghost", "give up the ghost", "spirit airlines",
        "team spirit", "holiday spirit", "christmas spirit",
        "paranormal activity", "ghost adventures", "us ghost adventures",
        "witch hunt", "witch-hunt", "political witch hunt",
        "haunting phone call", "haunting call", "haunting confession",
        "haunting final", "haunting last", "haunting reminder",
        "haunting power", "haunting portrait", "haunting photographs", "haunting photos",
        "haunting memory", "haunting words", "haunting image", "haunting voice",
    ),
    "Strange events & creatures": (
        "monster energy", "monster truck", "monster hunter", "cookie monster",
        "pocket monster", "creature comforts", "creature feature",
        "yeti cooler", "yeti's", "yeti rambler", "hard cooler", "tundra 35",
        "neanderthal", "neanderthals", "human species", "ancient people",
        "hominin", "hominid", "stone age", "bronze age", "iron age",
        "archaeologists", "archaeological excavation", "ancient tomb", "pharaoh",
    ),
}

# Topic signal & context definitions for editorial verification (strictly 3 active topics)
TOPIC_KEYWORDS = {
    "UFOs & unexplained": {
        "primary": (
            "ufo", "ufos", "uap", "uaps", "unidentified aerial", "unidentified anomalous",
            "unidentified flying", "flying saucer", "extraterrestrial", "non-human intelligence",
            "non-human", "nhi", "alien", "aliens", "alien encounter", "alien life",
            "alien spacecraft", "abduction", "roswell",
            "area 51", "aaro", "aatip", "aawsap", "immaculate constellation", "skywatcher",
            "sol foundation", "nuforc", "mufon", "majestic 12", "jal flight 1628",
            "drone mystery", "mystery drone", "mystery drones",
            "unidentified drone", "unidentified drones", "unknown drone", "drone incursion",
            "crash retrieval", "transmedium", "tic tac", "tic-tac", "glowing orb",
            "glowing craft", "mysterious craft", "flying craft",
            "metallic orb", "orb sighting", "sky sighting", "flying object", "aerial object",
            "aerial anomaly", "mysterious lights", "strange lights", "ufo disclosure",
            "uap disclosure", "alien disclosure", "ufo sighting", "uap sighting",
            "ufo files", "uap files", "pentagon ufo", "pentagon uap",
            "declassified ufo", "declassified uap",
            "нло", "неопознанный объект", "неопознанный летающий", "странные огни",
        ),
        "editorial_context": (
            "sighting", "sightings", "sighted", "pentagon", "congress",
            "lawmakers", "senate", "senator", "oversight", "hearing", "whistleblower",
            "declassified", "classified", "foia", "disclosure", "radar", "sonar", "flir",
            "pilot", "pilots", "airspace", "airport", "nuclear", "military", "navy",
            "air force", "dod", "dia", "cia", "fbi", "federal", "task force",
            "faa", "norad", "usaf", "raf", "mod",
            "witness", "witnesses", "footage", "video", "photos", "craft", "object",
            "phenomenon", "phenomena", "anomaly", "investigation", "investigate",
            "report", "reports", "reported", "records", "files", "documents",
            "exposed", "exposes", "secrets", "secret", "claims", "claim",
            "testimony", "bombshell", "return", "returns", "terrorize",
            "fleet", "fleets", "swarm", "swarms", "unseen", "newly", "released",
            "researchers", "scientists", "nasa", "aaro", "nuforc", "documentary",
            "mufon", "symposium", "study", "encounter", "spotted", "filmed", "captured",
            "lights in the sky", "mystery",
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
            "investigators", "evidence", "footage", "video", "photo", "camera", "cctv",
            "doorbell", "ring camera", "captured", "caught",
            "encounter", "reported", "report", "reports", "witness", "witnesses",
            "research", "study", "scientist", "researcher", "discovery", "folklore",
            "legend", "historical", "phenomenon", "phenomena",
            "archive", "case", "record", "files", "museum", "castle", "mansion", "survey",
            "police", "residents", "locals", "viral", "mystery", "mysterious", "bizarre", "strange",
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
            "rare animal", "rare creature", "rare sea creature", "bizarre creature", "unusual sighting",
            "creatures", "существо", "чудовище", "монстр", "криптид", "новый вид",
        ),
        "editorial_context": (
            "sighting", "sightings", "discovered", "discovery", "described", "found",
            "washed ashore", "shore", "shores", "coast", "beach", "captured", "caught",
            "footage", "video", "camera", "cctv", "scientists", "experts",
            "researchers", "biologist", "biologists", "marine", "wildlife", "expedition",
            "ocean", "deep-sea", "lake", "forest", "woods", "canyon", "investigation",
            "report", "reports", "reported", "feds", "files", "documentary", "viral",
            "witness", "study", "unusual", "rare", "mystery", "mysterious",
            "bizarre", "unexplained", "taxonomy", "el nino",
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
    # Sasquatch Chronicles is a podcast/listener-story feed, not an independent news publisher.
    # Its high-volume episode feed can otherwise dominate cryptid search results.
    if host == "sasquatchchronicles.com" or host.endswith(".sasquatchchronicles.com"):
        return True, "podcast_listener_story_source"
    # Known product listings, maker marketplaces, technical support forums,
    # entertainment catalogs, submission portals, and non-news UFO directories.
    if host in {
        "gaitcenter.com", "tindie.com", "bookcoverzone.com", "community.ui.com",
        "ippowerhouse.com", "chirpbooks.com", "podimo.com", "uapsightings.net",
        "sighted.com", "momentsapp.no", "athome.fandango.com", "gametrack.app",
        "st-jamespark.com", "starlust.org", "beyond-reality.org",
        "politicalsaucer.substack.com", "levitationproductions.com",
        "truefans.fm", "flickmovies.com",
    }:
        return True, "non_editorial_or_catalog_domain"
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

    # 4. Reject common Google News false positives that are about books,
    # directories, submission forms, games, or product-like services rather than events.
    ufo_catalog_phrases = (
        "secret ufo files", "illustrated history of ufos", "distributor lists",
        "about uap sightings", "submit a ufo video", "count the aliens",
        "replay uap sightings on a map", "alien life part",
        "responsible editorial policy", "ufo witness -", "shows |",
        "cast, ratings & reviews", "cast ratings and reviews",
        "prophecy", "predicted a ufo invasion", "ufo invasion?",
        "mysterious ufo encounters and reported meetings",
    )
    if any(phrase in title_l for phrase in ufo_catalog_phrases):
        return True, "ufo_catalog_or_submission_title"

    # 5. Non-editorial noise (gaming, music, movies, tours, jobs, finance, sponsored)
    for term, pattern in _NOISE_PATTERNS:
        if pattern.search(combined):
            return True, f"noise_term:{term}"

    if _EPISODE_RE.search(title_l):
        return True, "podcast_or_tv_episode"

    # Reject obvious game / store / book-review / social / horror-zine publishers by name/host
    if source_l in (
        "instagram", "facebook", "youtube", "linkedin", "x", "twitter", "tiktok",
        "reddit", "pinterest", "threads", "snapchat", "tubi", "pluto tv",
        "thecubicle", "morningsave", "world wide corals", "edmtrain", "axs",
        "ladders", "tickeron", "nuclear blast records", "providersearch.com",
        "asmodee usa", "asmodee", "hiraeth records",
    ) or source_l.endswith(" records") or any(
        tok in source_l
        for tok in (
            "xbox", "playstation", "gamer", "esports", "nexusmods", "rue morgue",
            "booktrib", "box office mojo", "goodreads", "ticketmaster", "eventbrite",
        )
    ) or any(re.search(rf"\b{tok}\b", source_l) for tok in ("games", "gaming", "soundcloud", "spotify", "etsy", "amazon", "walmart", "ebay")):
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
    """Evaluate whether an article genuinely matches one of the 3 active UI topics.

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

    # Guard Paranormal against true-crime/murder headlines using figurative words like "haunting" or "spirit"
    if ui_topic == "Paranormal":
        crime_markers = (
            "murdered", "murder trial", "homicide", "serial killer", "manslaughter",
            "dating app", "bumble", "domestic violence", "killed his", "killed her",
            "dahmer", "tragic photographs", "victims captured",
        )
        explicit_paranormal_markers = (
            "paranormal", "ghost", "poltergeist", "supernatural",
            "apparition", "exorcism", "haunted", "shadow figure",
        )
        if any(_contains_keyword(text, c) for c in crime_markers) and not any(
            _contains_keyword(text, p) for p in explicit_paranormal_markers
        ):
            return False, 0.0, "accidental_trap:true_crime_metaphor"

    if ui_topic == "UFOs & unexplained":
        defense_war_markers = (
            "ukraine", "russia", "nato", "finland", "artillery", "frontline",
            "defense contractor", "military aid", "arms deal", "munitions",
        )
        explicit_ufo_markers = (
            "ufo", "uap", "unidentified aerial", "unidentified anomalous",
            "unidentified flying", "extraterrestrial", "non-human intelligence",
            "mystery drone", "mystery drones", "aaro",
        )
        if any(_contains_keyword(text, w) for w in defense_war_markers) and not any(
            _contains_keyword(text, u) for u in explicit_ufo_markers
        ):
            return False, 0.0, "accidental_trap:defense_war_drone"

    spec = TOPIC_KEYWORDS.get(ui_topic)
    if not spec:
        return False, 0.0, "unsupported_topic"

    primary_terms = spec["primary"]
    context_terms = spec["editorial_context"]

    title_primary_hits = sum(1 for kw in primary_terms if _contains_keyword(title_l, kw))
    summary_primary_hits = sum(1 for kw in primary_terms if _contains_keyword(summary_l, kw))
    url_primary_hits = sum(1 for kw in primary_terms if len(kw) >= 3 and (kw.replace(" ", "-") in url_l or f"/{kw}/" in url_l))

    title_ctx_hits = sum(1 for kw in context_terms if _contains_keyword(title_l, kw))
    summary_ctx_hits = sum(1 for kw in context_terms if _contains_keyword(summary_l, kw))

    # Dedicated UFO sighting archives often use descriptive headlines without the
    # words UFO/UAP (for example, "silent white orbs over Seoul"). Their host itself
    # supplies the topic context, so do not discard genuine sighting records for that.
    dedicated_topic_hosts = {
        "UFOs & unexplained": (
            "uapglobe.com", "ufosighting.report", "ufoindex.com",
            "ufosightingsdaily.com", "latest-ufo-sightings.net",
        ),
        "Paranormal": (),
        "Strange events & creatures": (),
    }
    if from_thematic_section and not strict_source:
        from urllib.parse import urlparse as _urlparse
        host = (_urlparse(url).hostname or "").lower()
        if any(host == d or host.endswith("." + d) for d in dedicated_topic_hosts.get(ui_topic, ())):
            score = min(1.0, 0.74 + 0.10 * (title_primary_hits + summary_primary_hits))
            return True, score, "dedicated_archive_context"
        if title_primary_hits >= 1 or summary_primary_hits >= 1 or url_primary_hits >= 1:
            score = min(1.0, 0.68 + 0.14 * title_primary_hits + 0.05 * (title_ctx_hits + summary_ctx_hits))
            return True, score, "thematic_section_match"
        return False, 0.0, "no_topic_signal_in_multitopic_section"

    # General feeds, broad newsrooms, and fallback search require explicit topic + editorial context
    if title_primary_hits == 0 and summary_primary_hits == 0 and url_primary_hits == 0:
        return False, 0.0, "no_topic_signal"

    # A clear topic keyword in the headline is already a strong editorial signal.
    # Requiring a second context word here discarded legitimate short news headlines
    # such as "UFO sighting reported..." when RSS summaries were missing or very short.
    # Keep the stricter two-keyword + context rule only for summary-only matches.
    if ui_topic in ("UFOs & unexplained", "Paranormal", "Strange events & creatures"):
        if title_primary_hits == 0 and url_primary_hits == 0:
            if summary_primary_hits < 2 or (title_ctx_hits + summary_ctx_hits) == 0:
                return False, 0.0, "weak_accidental_mention"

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
