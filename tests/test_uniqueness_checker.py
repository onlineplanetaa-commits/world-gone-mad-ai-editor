"""Unit and integration tests for World Gone Mad multi-channel uniqueness checker."""

from __future__ import annotations

import base64
import importlib
import os
import sys
import types
import unittest
from urllib.parse import quote_plus

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import uniqueness_checker as uc


class FragmentAndNormalizationTests(unittest.TestCase):
    def test_selects_8_to_12_fragments_spread_across_article(self):
        short_article = (
            "Military pilots stationed along the Atlantic coast recorded luminous aerial spheres moving silently against high altitude winds during routine night training flights. "
            "Radar technicians aboard two guided missile destroyers corroborated multiple rapid altitude drops across calibrated tracking screens near Norfolk."
        )
        self.assertGreaterEqual(len(short_article), 250)
        frags_short = uc.select_uniqueness_fragments(short_article, min_queries=8, max_queries=12)
        self.assertGreaterEqual(len(frags_short), 8)
        self.assertLessEqual(len(frags_short), 12)

        # Long 20,000+ char article should pick 12 fragments covering start, middle, and end
        sentences = [
            f"Section {i} documents eyewitness testimony from county investigators examining luminous objects hovering over reservoir ridge {i} in northern Oregon."
            for i in range(1, 140)
        ]
        long_article = " ".join(sentences)
        self.assertGreater(len(long_article), 18000)
        frags_long = uc.select_uniqueness_fragments(long_article, min_queries=8, max_queries=12)
        self.assertEqual(len(frags_long), 12)
        self.assertIn("Section 1 ", frags_long[0])
        self.assertIn("Section 139 ", frags_long[-1])

    def test_exact_phrase_and_keyword_extraction(self):
        specs = uc.build_fragment_specs(
            "Pentagon investigators at the All-domain Anomaly Resolution Office released seventeen newly declassified radar dossiers covering offshore Pacific encounters in 2025. "
            "Independent aerospace engineers reviewed telemetry frames alongside coastal weather balloon logs from three neighboring naval installations. "
            "Witnesses aboard a commercial fishing vessel reported silent orange spheres hovering roughly forty meters above calm ocean swells before accelerating eastward."
        )
        self.assertGreaterEqual(len(specs), 8)
        for sp in specs:
            self.assertTrue(sp.exact_phrase)
            self.assertTrue(sp.keyword_query)
            self.assertNotIn('"', sp.exact_phrase)

    def test_url_unwrapping_and_excluded_sites(self):
        target = "https://thedebrief.org/sample-uap-report"
        b64 = base64.urlsafe_b64encode(target.encode("utf-8")).decode("ascii").rstrip("=")
        bing_ck = f"https://www.bing.com/ck/a?!&&p=123&u=a1{b64}&ntb=1"
        self.assertEqual(uc.unwrap_search_url(bing_ck), target)

        bing_news = "http://www.bing.com/news/apiclick.aspx?ref=FexRss&url=" + quote_plus(target)
        self.assertEqual(uc.unwrap_search_url(bing_news), target)

        ddg = "https://duckduckgo.com/l/?uddg=" + quote_plus(target)
        self.assertEqual(uc.unwrap_search_url(ddg), target)

        yahoo = "https://r.search.yahoo.com/_ylt=123/RU=" + quote_plus(target) + "/RK=2"
        self.assertEqual(uc.unwrap_search_url(yahoo), target)

        self.assertTrue(uc._is_usable_candidate_url("https://ua-stena.info/ufo-article"))
        self.assertFalse(uc._is_usable_candidate_url("https://www.youtube.com/watch?v=abc"))
        self.assertTrue(uc._is_usable_candidate_url(target))


class GoogleNewsHtmlParsingTests(unittest.TestCase):
    def test_extracts_publisher_urls_from_news_tab_html(self):
        sample = (
            '<div class="SoaBEf"><a href="https://ua-stena.info/mysterious-cube/">'
            '<div>Mysterious Cube the Size of the Moon Spotted in NASA Image of the Sun</div>'
            '</a><div>World Gone Mad article details and publisher summary.</div></div>'
        )
        hits = uc._parse_google_news_html_results(sample)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["link"], "https://ua-stena.info/mysterious-cube/")
        self.assertIn("Mysterious Cube", hits[0]["title"])


class HeadlineSearchTests(unittest.TestCase):
    def test_extracts_pasted_headline_for_google_news_search(self):
        article = (
            "Mysterious Cube the Size of the Moon Spotted in NASA Image of the Sun\n\n"
            "Researchers examining a solar image noticed an unusual dark shape."
        )
        self.assertEqual(
            uc._extract_headline_search_phrase(article),
            "Mysterious Cube the Size of the Moon Spotted in NASA Image of the Sun",
        )

    def test_ignores_short_non_headline_first_line(self):
        self.assertEqual(
            uc._extract_headline_search_phrase("NASA\n\nA longer article body follows here."),
            "",
        )


class SimilarityAndHonestScoringTests(unittest.TestCase):
    def test_5_word_shingles_and_matched_fragment(self):
        source_a = (
            "Federal aviation controllers near Phoenix confirmed three simultaneous primary radar tracks crossing restricted desert airspace shortly after midnight. "
            "Civilian observers along Camelback Ridge photographed a silent triangular formation displaying amber perimeter lights before vanishing northward. "
            "Defense spokespersons declined to comment on classified sensor logs pending completion of an interagency technical review."
        )
        source_b = (
            "Coastal fishermen near Aberdeen pulled an unidentified elongated carcass entangled in deepwater kelp nets after severe autumn gales battered the harbor. "
            "Marine biologists collecting tissue samples noted unusual cartilaginous plates along the dorsal ridge not matching common basking shark specimens."
        )
        patchwork_article = source_a + "\n\n" + source_b + "\n\n" + (
            "Independent archival librarians in Edinburgh discovered handwritten parish ledgers describing strange luminous pillars hovering above foggy moorlands in 1894."
        )

        # Unrelated text on same topic must not falsely match
        unrelated = (
            "Pentagon briefings highlighted budget allocations for coastal radar upgrades while lawmakers debated declassification timelines across Capitol Hill committees."
        )
        pct_unrel, cnt_unrel, _ = uc.text_similarity_details(patchwork_article, unrelated)
        self.assertEqual(cnt_unrel, 0)
        self.assertEqual(pct_unrel, 0)

        # Patchwork vs Source A & Source B
        pct_a, cnt_a, _ = uc.text_similarity_details(patchwork_article, source_a)
        pct_b, cnt_b, _ = uc.text_similarity_details(patchwork_article, source_b)
        self.assertGreaterEqual(cnt_a, 10)
        self.assertGreaterEqual(cnt_b, 10)
        self.assertGreater(pct_a, 20)
        self.assertGreater(pct_b, 15)

        excerpt = uc.extract_best_matching_fragment(patchwork_article, source_a + "\n\nUnrelated trailer sentence at the bottom of the page.")
        self.assertIn("Phoenix", excerpt)

    def test_mocked_multi_source_uniqueness_and_captcha_diagnostics(self):
        source_a_url = "https://example-ufo-news.org/phoenix-radar-tracks"
        source_b_url = "https://example-cryptid-journal.org/aberdeen-carcass"
        blocked_url = "https://cloudflare-protected.example.com/blocked-post"
        excluded_url = "https://ua-stena.info/copied-junk"

        source_a_text = (
            "Federal aviation controllers near Phoenix confirmed three simultaneous primary radar tracks crossing restricted desert airspace shortly after midnight. "
            "Civilian observers along Camelback Ridge photographed a silent triangular formation displaying amber perimeter lights before vanishing northward. "
            "Defense spokespersons declined to comment on classified sensor logs pending completion of an interagency technical review."
        )
        source_b_text = (
            "Coastal fishermen near Aberdeen pulled an unidentified elongated carcass entangled in deepwater kelp nets after severe autumn gales battered the harbor. "
            "Marine biologists collecting tissue samples noted unusual cartilaginous plates along the dorsal ridge not matching common basking shark specimens."
        )
        submitted_article = source_a_text + "\n\n" + source_b_text

        b64_a = base64.urlsafe_b64encode(source_a_url.encode()).decode().rstrip("=")

        def fake_http_get(url, *, headers, timeout=(5.0, 9.0)):
            if "search.seznam.cz" in url:
                html_body = (
                    f'<a data-e-a="heading" href="{source_a_url}">Phoenix Radar Tracks</a>'
                    f'<a data-e-a="heading" href="{excluded_url}">Excluded Site</a>'
                    f'<a data-e-a="heading" href="{blocked_url}">Blocked Site</a>'
                )
                return 200, html_body, html_body.encode("utf-8")
            if "bing.com/news/search" in url:
                rss = (
                    f"<rss><channel><item><title>Aberdeen Carcass</title>"
                    f"<link>https://www.bing.com/news/apiclick.aspx?url={quote_plus(source_b_url)}</link>"
                    f"<description>Marine biologists examining carcass</description></item></channel></rss>"
                )
                return 200, rss, rss.encode("utf-8")
            if "news.google.com/rss/search" in url:
                rss = "<rss><channel></channel></rss>"
                return 200, rss, rss.encode("utf-8")
            if "en.wikipedia.org/w/api.php" in url:
                return 200, '{"query":{"search":[]}}', b'{"query":{"search":[]}}'
            if "www.bing.com/search" in url:
                html_body = f'<li class="b_algo"><h2><a href="https://www.bing.com/ck/a?!&u=a1{b64_a}">Phoenix Bing</a></h2><p>Radar tracks</p></li>'
                return 200, html_body, html_body.encode("utf-8")
            if "html.duckduckgo.com" in url:
                cap = "<html><title>DuckDuckGo</title><script src='/anomaly.js'></script>Select all squares</html>"
                return 202, cap, cap.encode("utf-8")
            return 404, "", b""

        def fake_fetch(url):
            if url == source_a_url:
                return source_a_text, ""
            if url == source_b_url:
                return source_b_text, ""
            if url == excluded_url:
                return source_a_text, ""
            if url == blocked_url:
                return "Just a moment... Enable JavaScript and cookies to continue", ""
            return "", "Not found"

        orig_get = uc._http_get
        uc._http_get = fake_http_get
        try:
            result = uc.run_uniqueness_check(submitted_article, fake_fetch)
        finally:
            uc._http_get = orig_get

        # Both source A and source B matched -> union covers nearly 100% -> uniqueness near 0%
        self.assertEqual(result["checked_sources"], 3)
        self.assertEqual(result["failed_sources"], 1)
        self.assertEqual(len(result["matches"]), 3)
        self.assertIsNotNone(result["uniqueness"])
        self.assertLessEqual(result["uniqueness"], 10)
        # The uniqueness checker must include the user's own domain; aggregation exclusions do not apply here.
        self.assertTrue(any("ua-stena.info" in m["link"] for m in result["matches"]))
        # Matched fragments must come from downloaded page texts
        excerpts = " ".join(m["excerpt"] for m in result["matches"])
        self.assertIn("Phoenix", excerpts)
        self.assertIn("Aberdeen", excerpts)
        # Diagnostics accurately reflect working & CAPTCHA-blocked engines
        diag_map = {d["provider"]: d for d in result["diagnostics"]}
        self.assertEqual(diag_map["Seznam Web"]["status"], "ok")
        self.assertEqual(diag_map["Bing News RSS"]["status"], "ok")
        self.assertEqual(diag_map["Bing Web HTML"]["status"], "ok")
        self.assertEqual(diag_map["DuckDuckGo HTML"]["status"], "blocked")
        self.assertIn("202", diag_map["DuckDuckGo HTML"]["http_codes"])

    def test_zero_checked_pages_never_returns_100_percent(self):
        article = (
            "Observatory astronomers stationed in northern Chile captured four high-resolution infrared frames of an uncatalogued metallic body gliding silently over Andean ridges. "
            "Follow-up radar sweeps failed to confirm orbital debris signatures matching commercial satellites or sounding rockets launched during the same evening."
        )

        def fake_http_get(url, *, headers, timeout=(5.0, 9.0)):
            if "search.seznam.cz" in url:
                body = '<a data-e-a="heading" href="https://paywalled.example.com/story-1">Paywalled Story</a>'
                return 200, body, body.encode("utf-8")
            if "html.duckduckgo.com" in url:
                return 202, "anomaly.js challenge", b"anomaly.js challenge"
            return 200, "<rss><channel></channel></rss>", b"<rss><channel></channel></rss>"

        def fake_fetch_fail(url):
            return "", "HTTP 403 paywall"

        orig_get = uc._http_get
        uc._http_get = fake_http_get
        try:
            res = uc.run_uniqueness_check(article, fake_fetch_fail)
        finally:
            uc._http_get = orig_get

        self.assertEqual(res["checked_sources"], 0)
        self.assertEqual(res["failed_sources"], 1)
        self.assertIsNone(res["uniqueness"])
        self.assertEqual(res["matches"], [])

    def test_normalization_preserves_acronyms_possessives_and_zero_width_chars(self):
        left = "The U.S. Pentagon\u2019s All-domain Anomaly Resolution Office released new\u200b coastal radar\u00ad telemetry logs in December."
        right = "the us pentagon all-domain anomaly resolution office released new coastal radar telemetry logs in december"
        pct, cnt, _ = uc.text_similarity_details(left, right)
        self.assertGreaterEqual(cnt, 5)
        self.assertEqual(pct, 100)

    def test_syndicated_duplicate_shingles_not_double_counted_and_bing_quota_checked(self):
        shared_text = (
            "Independent coastal seismologists recorded nineteen brief acoustic tremors beneath basalt bedrock shelves near Anchorage during winter tidal surges. "
            "Regional monitoring technicians inspected submarine power cables and hydrophone moorings without identifying mechanical faults."
        )
        unique_tail = (
            "Separate archival meteorologists in Reykjavik catalogued pale stratospheric twilight bands drifting slowly above volcanic ridges before dawn. "
            "Balloon radiosondes confirmed undisturbed polar wind shear throughout the entire observation period across western Iceland."
        )
        article = shared_text + "\n\n" + unique_tail

        # 36 Seznam URLs (unrelated) + 12 Bing Web HTML URLs (including 2 syndicated mirrors with IDENTICAL shared_text)
        seznam_urls = [f"https://seznam-host-{i}.example.org/story-{i}" for i in range(36)]
        bing_urls = [f"https://bing-host-{i}.example.org/story-{i}" for i in range(12)]
        fetched_urls = []

        def fake_http_get(url, *, headers, timeout=(5.0, 9.0)):
            if "search.seznam.cz" in url:
                links = "".join(f'<a data-e-a="heading" href="{u}">Seznam Story {i}</a>' for i, u in enumerate(seznam_urls[:10]))
                return 200, links, links.encode("utf-8")
            if "www.bing.com/search" in url:
                items = []
                for i, u in enumerate(bing_urls):
                    b64 = base64.urlsafe_b64encode(u.encode()).decode().rstrip("=")
                    items.append(f'<li class="b_algo"><h2><a href="https://www.bing.com/ck/a?!&u=a1{b64}">Bing Story {i}</a></h2><p>Snippet {i}</p></li>')
                html_body = "".join(items)
                return 200, html_body, html_body.encode("utf-8")
            if "html.duckduckgo.com" in url:
                return 202, "anomaly.js challenge", b"anomaly.js challenge"
            return 200, "<rss><channel></channel></rss>", b"<rss><channel></channel></rss>"

        def fake_fetch(url):
            fetched_urls.append(url)
            # Both bing-host-0 and bing-host-1 carry the EXACT SAME shared_text (syndication)
            if url in (bing_urls[0], bing_urls[1]):
                return shared_text + " Extra unrelated footer sentences about municipal harbor budgets.", ""
            return (
                "Completely unrelated museum exhibition article about medieval pottery shards unearthed in northern Bohemia "
                "alongside ceramic kiln fragments and brass coinage from fourteenth century trading settlements."
            ), ""

        orig_get = uc._http_get
        uc._http_get = fake_http_get
        try:
            res = uc.run_uniqueness_check(article, fake_fetch)
        finally:
            uc._http_get = orig_get

        diag_map = {d["provider"]: d for d in res["diagnostics"]}
        # Bing Web HTML found 12 URLs and MUST have pages actually fetched (not starved to 0/0!)
        self.assertGreaterEqual(diag_map["Bing Web HTML"]["pages_fetched"], 5)
        self.assertTrue(any(u.startswith("https://bing-host-") for u in fetched_urls))

        # Two syndicated mirrors matching the SAME ~50% passage must NOT double-count to 0% unique!
        self.assertEqual(len(res["matches"]), 2)
        self.assertGreaterEqual(res["uniqueness"], 40)
        self.assertLessEqual(res["uniqueness"], 65)
        self.assertEqual(res["uniqueness"] + res["combined_overlap"], 100)


class WebAppUniquenessRouteTests(unittest.TestCase):
    def test_web_app_uniqueness_route_and_clean_helper_defined(self):
        injected = []
        for mod_name in ("requests", "bs4", "feedparser", "flask"):
            if mod_name in sys.modules:
                continue
            try:
                __import__(mod_name)
                continue
            except ImportError:
                pass
            mod = types.ModuleType(mod_name)
            if mod_name == "bs4":
                mod.BeautifulSoup = lambda *a, **k: None
            elif mod_name == "feedparser":
                mod.parse = lambda *a, **k: types.SimpleNamespace(entries=[])
            elif mod_name == "flask":
                class _StubFlask:
                    def __init__(self, *a, **k):
                        self.routes = {}
                    def get(self, p):
                        return lambda fn: self.routes.setdefault(("GET", p), fn) or fn
                    def post(self, p):
                        return lambda fn: self.routes.setdefault(("POST", p), fn) or fn
                    def run(self, *a, **k):
                        pass
                mod.Flask = _StubFlask
                mod.jsonify = lambda *a, **k: a
                mod.render_template_string = lambda tpl, **kw: tpl
                mod.request = types.SimpleNamespace(form={}, args={})
            sys.modules[mod_name] = mod
            injected.append(mod_name)

        try:
            wa = importlib.import_module("web_app")
            self.assertTrue(callable(getattr(wa, "_clean", None)))
            self.assertTrue(callable(getattr(wa, "check_text_uniqueness", None)))
            self.assertIn("Диагностика поисковых источников", wa.UNIQUENESS_PAGE)
            self.assertIn("1–2 минут", wa.UNIQUENESS_PAGE)
            self.assertIn("Этап 1", wa.UNIQUENESS_PAGE)
            self.assertIn("Этап 2", wa.UNIQUENESS_PAGE)

            orig_req = wa.request
            orig_render = wa.render_template_string
            orig_check = wa.check_text_uniqueness
            captured = {}
            try:
                wa.render_template_string = lambda tpl, **kw: captured.update(kw) or tpl
                wa.request = types.SimpleNamespace(form={"article_text": "Too short"}, args={})
                wa.uniqueness_check()
                self.assertIn("250", captured.get("error", ""))

                long_text = "word " * 7000
                called_with = {}
                wa.check_text_uniqueness = lambda txt: called_with.setdefault("txt", txt) and {
                    "uniqueness": 100, "combined_overlap": 0, "checked_sources": 3, "failed_sources": 0,
                    "total_urls_found": 3, "total_queries_sent": 20, "sources_total": 6, "sources_working": 3,
                    "sources_blocked": 1, "matches": [], "queries": 12,
                    "elapsed_seconds": 1.0, "diagnostics": [], "fetch_failures": [], "note": "ok",
                }
                wa.request = types.SimpleNamespace(form={"article_text": long_text}, args={})
                wa.uniqueness_check()
                self.assertEqual(len(called_with["txt"]), 30000)
                self.assertEqual(captured["result"]["uniqueness"], 100)
            finally:
                wa.request = orig_req
                wa.render_template_string = orig_render
                wa.check_text_uniqueness = orig_check
        finally:
            for m in injected:
                sys.modules.pop(m, None)


if __name__ == "__main__":
    unittest.main(verbosity=2)