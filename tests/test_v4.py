"""اختبارات إصدار 4: المتاجر، الحكم على العروض، عدّاد الاستهلاك، RSS، الجدولة الذكية، التذكيرات، الملكية، سجل الأسعار."""
import gzip
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from dealhunter import alerts, api, db, feeds, giveaways, notify, steamstore, storage  # noqa: E402
from dealhunter.engine import EPIC_LAG, EPIC_SAFETY, Engine, norm  # noqa: E402
from dealhunter.server import Server  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        storage.DIR = Path(self.tmp.name)
        self._stores = (dict(api.STORES), dict(api.ALL_STORES))

    def tearDown(self):
        api.STORES.clear()
        api.STORES.update(self._stores[0])
        api.ALL_STORES.clear()
        api.ALL_STORES.update(self._stores[1])
        self.tmp.cleanup()


class Notifier:
    def __init__(self):
        self.sent, self.toast = [], None

    def send(self, title, msg, url=None, image=None, only=None):
        self.sent.append((title, msg))

    def channels(self):
        return {"toast": True, "discord": False, "telegram": False}

    def test(self, ch):
        return True, "ok"


class patch:
    """بيستبدل خصائص في موديول مؤقتاً ويرجّعها الأصلية بعد كده (حتى لو الاختبار فشل)."""

    def __init__(self, obj, **attrs):
        self.obj, self.attrs, self.old = obj, attrs, {}

    def __enter__(self):
        for k, v in self.attrs.items():
            self.old[k] = getattr(self.obj, k)
            setattr(self.obj, k, v)

    def __exit__(self, *exc):
        for k, v in self.old.items():
            setattr(self.obj, k, v)


def serve(handler):
    srv = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def free_game(title="Hades II", end=None, store="Epic", app=None):
    n = norm(title)
    return {"id": f"{store}:{n}", "dbkey": n, "title": title, "store": store, "url": "https://x/" + n, "image": None,
            "normal": 25.0, "end_ts": end, "start_ts": None, "note": "", "app": app}


STORE_ROWS = [{"storeID": "1", "storeName": "Steam", "isActive": 1}, {"storeID": "11", "storeName": "Humble Store", "isActive": 1},
              {"storeID": "99", "storeName": "Shady Keys Ltd", "isActive": 1}, {"storeID": "7", "storeName": "GOG", "isActive": 0}]


class TestStores(Base):
    def setUp(self):
        super().setUp()
        self.orig = api.get_json
        api.get_json = lambda url, timeout=12: STORE_ROWS

    def tearDown(self):
        api.get_json = self.orig
        super().tearDown()

    def test_default_is_trusted_only_but_catalog_has_all_active(self):
        self.assertEqual(api.refresh_stores(), "1,11")
        self.assertEqual(sorted(api.ALL_STORES), ["1", "11", "99"])      # الغير نشط (GOG) مش بيظهر
        self.assertEqual(api.store_name("99"), "Shady Keys Ltd")        # اسم المتجر بيظهر حتى لو مش موثوق

    def test_user_selection_wins_and_ignores_unknown_ids(self):
        api.refresh_stores()
        storage.put("stores_on", ["1", "99", "555", "abc"])
        self.assertEqual(api.trusted_ids(), "1,99")
        storage.put("stores_on", [])
        self.assertEqual(api.trusted_ids(), "1,11")

    def test_engine_caches_store_list_for_three_days(self):
        calls = []
        with patch(api, refresh_stores=lambda: calls.append(1) or api.trusted_ids()):
            api.ALL_STORES.update({"1": "Steam"})
            eng = Engine(Notifier())
            eng.ensure_stores(1000.0)
            self.assertEqual(len(calls), 1)
            eng.ensure_stores(1000.0 + 86400)               # لسه جوه الـ 3 أيام: مفيش نت
            self.assertEqual(len(calls), 1)
            eng.ensure_stores(1000.0 + 4 * 86400)           # عدّى: بيجدّد
            self.assertEqual(len(calls), 2)

    def test_store_cache_loaded_on_start(self):
        api.ALL_STORES.clear()
        storage.put("store_cache", {"ts": time.time(), "all": {"1": "Steam", "11": "Humble Store"}, "trusted": {"11": "Humble"}})
        Engine(Notifier())
        self.assertEqual(api.ALL_STORES["11"], "Humble Store")
        self.assertEqual(api.trusted_ids(), "11")

    def test_catalog_marks_trusted_and_selected(self):
        eng = Engine(Notifier())
        api.refresh_stores()
        storage.put("store_cache", {"ts": time.time(), "all": dict(api.ALL_STORES), "trusted": dict(api.STORES)})
        storage.put("stores_on", ["99"])
        cat = {s["id"]: s for s in eng.store_catalog()}
        self.assertTrue(cat["1"]["trusted"] and not cat["1"]["on"])
        self.assertTrue(cat["99"]["on"] and not cat["99"]["trusted"])


class TestDealsCoverage(Base):
    def test_many_sort_orders_deduped_by_game(self):
        urls = []

        def fake(url, timeout=12):
            urls.append(url)
            sale = 5.0 - len(urls) * 0.5
            return [{"dealID": f"d{len(urls)}", "gameID": "1", "title": "Same Game", "salePrice": str(sale), "normalPrice": "50",
                     "savings": "90", "storeID": "1", "steamAppID": "10", "metacriticScore": "80", "steamRatingPercent": "93"},
                    {"dealID": f"u{len(urls)}", "gameID": str(100 + len(urls)), "title": f"Unique {len(urls)}", "salePrice": "9",
                     "normalPrice": "30", "savings": "70", "storeID": "1", "steamAppID": "0"}]
        orig, api.get_json = api.get_json, fake
        try:
            deals = api.cheap_deals()
        finally:
            api.get_json = orig
        self.assertEqual(len(urls), len(api.DEAL_QUERIES))
        self.assertGreaterEqual(len(urls), 4)
        same = [d for d in deals if d["game_id"] == "1"]
        self.assertEqual(len(same), 1)                                   # نفس اللعبة مرة واحدة بأرخص سعر
        self.assertEqual(same[0]["sale"], min(5.0 - i * 0.5 for i in range(1, len(urls) + 1)))
        self.assertEqual(same[0]["rating"], 93)
        self.assertEqual(len(deals), 1 + len(urls))

    def test_one_source_failing_does_not_lose_the_rest(self):
        n = {"i": 0}

        def fake(url, timeout=12):
            n["i"] += 1
            if n["i"] == 3:
                raise api.ApiError("HTTP 503")
            return [{"dealID": f"d{n['i']}", "gameID": str(n["i"]), "title": "G", "salePrice": "5", "normalPrice": "50",
                     "savings": "90", "storeID": "1", "steamAppID": "0"}]
        orig, api.get_json = api.get_json, fake
        try:
            self.assertEqual(len(api.cheap_deals()), len(api.DEAL_QUERIES) - 1)
        finally:
            api.get_json = orig


class TestVerdict(unittest.TestCase):
    def d(self, sale=10.0, off=80.0, mc=0, rating=0):
        return {"game_id": "1", "sale": sale, "savings": off, "metacritic": mc, "rating": rating}

    def test_buy_at_historic_low(self):
        v = api.verdict(self.d(sale=10.0, off=60), {"1": 10.0})
        self.assertEqual(v["level"], "buy")
        self.assertIn("أقل سعر في تاريخها", v["why"])

    def test_buy_big_discount_good_rating_no_history(self):
        self.assertEqual(api.verdict(self.d(off=80, rating=92))["level"], "buy")

    def test_wait_when_far_above_low(self):
        v = api.verdict(self.d(sale=15.0, off=50), {"1": 10.0})
        self.assertEqual(v["level"], "wait")
        self.assertTrue(any("أغلى" in w for w in v["why"]))

    def test_wait_on_small_discount_and_weak_game(self):
        self.assertEqual(api.verdict(self.d(off=20))["level"], "wait")
        self.assertEqual(api.verdict(self.d(off=55, mc=45))["level"], "wait")

    def test_ok_in_the_middle(self):
        self.assertEqual(api.verdict(self.d(off=55, mc=70))["level"], "ok")

    def test_at_most_three_reasons(self):
        self.assertLessEqual(len(api.verdict(self.d(sale=10, off=80, mc=90), {"1": 10.0})["why"]), 3)


class TestUsageCounters(Base):
    def test_counts_requests_bytes_cache_and_failures(self):
        payload = json.dumps({"a": 1}).encode()

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path == "/bad":
                    self.send_response(404)
                    self.end_headers()
                    return
                if self.headers.get("If-None-Match") == '"v"':
                    self.send_response(304)
                    self.end_headers()
                    return
                body = gzip.compress(payload)
                self.send_response(200)
                self.send_header("ETag", '"v"')
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv, base = serve(H)
        before = dict(api.USAGE)
        try:
            api.get_json_ex(base + "/x", conditional=True)
            api.get_json_ex(base + "/x", conditional=True)
            with self.assertRaises(api.ApiError):
                api.fetch_ex(base + "/bad", retries=0)
        finally:
            srv.shutdown()
            srv.server_close()
        d = {k: api.USAGE[k] - before[k] for k in api.USAGE}
        self.assertEqual((d["req"], d["cached"], d["fail"]), (3, 1, 1))
        self.assertGreater(d["bytes"], 0)

    def test_max_bytes_blocks_huge_response(self):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                body = b"x" * 5000
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv, base = serve(H)
        try:
            with self.assertRaises(api.ApiError):
                api.fetch_ex(base + "/", max_bytes=1000, retries=0)
            self.assertEqual(len(api.fetch_ex(base + "/", max_bytes=9000, retries=0)[0]), 5000)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_engine_accumulates_daily_usage(self):
        eng = Engine(Notifier())
        api._count(req=4, bytes=2048, cached=3)
        eng._flush_usage()
        u = eng.usage_view()
        self.assertEqual((u["req"], u["bytes"], u["cached"]), (4, 2048, 3))
        api._count(req=1, bytes=100)
        eng._flush_usage()
        self.assertEqual(eng.usage_view()["req"], 5)
        storage.put("usage", {**storage.get("usage"), "day": "2000-01-01"})   # يوم قديم: العدّاد اليومي بيتصفّر والإجمالي لأ
        u = eng.usage_view()
        self.assertEqual((u["req"], u["total_req"]), (0, 5))


RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>FREE: Cool Game on GOG</title><link>https://gog.example/cool</link><guid>g1</guid><pubDate>Wed, 10 Dec 2026 10:00:00 GMT</pubDate>
<description>&lt;p&gt;Grab it &lt;b&gt;now&lt;/b&gt;&lt;/p&gt;</description></item>
<item><title>Sale on socks</title><link>https://x.example/socks</link><guid>g2</guid></item>
<item><title>No link item</title><guid>g3</guid></item></channel></rss>"""
ATOM = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>t</title>
<entry><title>Humble giveaway</title><id>tag:1</id><updated>2026-12-11T09:30:00Z</updated>
<link rel="alternate" href="https://humble.example/g"/><summary>100% off today</summary></entry></feed>"""


class TestFeeds(Base):
    def test_parse_rss_and_atom(self):
        items = feeds.parse(RSS)
        self.assertEqual([i["id"] for i in items], ["g1", "g2", "g3"])
        self.assertEqual(items[0]["summary"], "Grab it now")                 # HTML اتنضّف
        self.assertEqual(items[2]["url"], "")                                  # من غير لينك: بيتقبل بس مفيش رابط
        self.assertTrue(items[0]["ts"] and items[0]["ts"] > 1.7e9)
        at = feeds.parse(ATOM)
        self.assertEqual((at[0]["title"], at[0]["url"], at[0]["id"]), ("Humble giveaway", "https://humble.example/g", "tag:1"))
        self.assertTrue(at[0]["ts"])

    def test_not_a_feed(self):
        with self.assertRaises(api.ApiError):
            feeds.parse(b"<html><body>hi</body></html>")
        with self.assertRaises(api.ApiError):
            feeds.parse(b"not xml at all <<<")
        self.assertEqual(feeds.parse(b'<rss version="2.0"><channel></channel></rss>'), [])

    def test_keywords(self):
        it = feeds.parse(RSS)
        kws = feeds.keywords("free, 100%\u060c giveaway")
        self.assertEqual([i["id"] for i in it if feeds.matches(i, kws)], ["g1"])
        self.assertEqual(len([i for i in it if feeds.matches(i, [])]), 3)       # من غير كلمات = الكل

    def test_url_validation(self):
        for ok in ("https://www.reddit.com/r/GameDeals/.rss", "http://example.com/feed.xml"):
            self.assertTrue(feeds.valid_url(ok), ok)
        for bad in ("ftp://x.com/f", "file:///etc/passwd", "http://localhost/x", "http://127.0.0.1:8000/x", "http://192.168.1.5/f",
                    "http://169.254.169.254/latest", "https://user:pw@x.com/f", "javascript:alert(1)", "", "x.com/feed"):
            self.assertFalse(feeds.valid_url(bad), bad)

    def test_engine_seeds_silently_then_notifies_only_matching_new_items(self):
        n = Notifier()
        eng = Engine(n)
        eng.add_feed("https://f.example/rss", "Deals Blog", "free, giveaway", True)
        orig, state = feeds.fetch, {"items": feeds.parse(RSS)}
        feeds.fetch = lambda url: (state["items"], False)
        try:
            msgs = []
            eng.task_feeds(time.time(), msgs)
            self.assertEqual(msgs, [])                                          # أول مرة: تسجيل بس
            self.assertEqual([i["id"] for i in eng.data["feeds"]], ["g1"])
            more = feeds.parse(ATOM) + feeds.parse(RSS)
            more.append({"id": "g9", "title": "Boring news", "url": "https://x/9", "ts": 5.0, "summary": ""})
            state["items"] = more
            msgs = []
            eng.task_feeds(time.time(), msgs)
            self.assertEqual([m[1] for m in msgs], ["Humble giveaway"])          # الجديد المطابق بس
            msgs = []
            eng.task_feeds(time.time(), msgs)
            self.assertEqual(msgs, [])                                          # مبيتكررش
            self.assertTrue(eng.feed_status["https://f.example/rss"]["ok"])
        finally:
            feeds.fetch = orig

    def test_feed_failure_is_reported_and_other_feed_survives(self):
        eng = Engine(Notifier())
        eng.add_feed("https://a.example/rss", "A")
        eng.add_feed("https://b.example/rss", "B")
        orig = feeds.fetch

        def fake(url):
            if "a.example" in url:
                raise api.ApiError("HTTP 500")
            return feeds.parse(RSS), False
        feeds.fetch = fake
        try:
            eng.task_feeds(time.time(), [])                                     # واحد وقع: مفيش استثناء
            self.assertFalse(eng.feed_status["https://a.example/rss"]["ok"])
            self.assertTrue(eng.feed_status["https://b.example/rss"]["ok"])
            feeds.fetch = lambda url: (_ for _ in ()).throw(api.ApiError("down"))
            with self.assertRaises(api.ApiError):
                eng.task_feeds(time.time(), [])                                 # كلهم وقعوا: backoff
        finally:
            feeds.fetch = orig


class TestSmartSchedule(Base):
    def setUp(self):
        super().setUp()
        self.eng = Engine(Notifier())

    def test_epic_next_check_is_right_after_the_known_expiry(self):
        now = 1_000_000.0
        self.eng.data["epic_cur"] = [{"end_ts": now + 2 * 3600, "title": "x"}]
        nxt = self.eng.next_run("epic", now)
        self.assertEqual(nxt, now + 2 * 3600 + EPIC_LAG)                         # مفيش فحص في النص

    def test_epic_safety_poll_when_expiry_is_far(self):
        now = 1_000_000.0
        self.eng.data["epic_cur"] = [{"end_ts": now + 6 * 86400, "title": "x"}]
        self.assertEqual(self.eng.next_run("epic", now), now + EPIC_SAFETY)      # فحص أمان كل 3 ساعات
        storage.put("mode", "eco")
        self.assertEqual(self.eng.next_run("epic", now), now + EPIC_SAFETY * 2)  # وضع التوفير بيضاعفه

    def test_epic_takes_the_earliest_of_expiry_and_upcoming_start(self):
        now = 1_000_000.0
        self.eng.data["epic_cur"] = [{"end_ts": now + 3000, "title": "a"}]
        self.eng.data["epic_up"] = [{"start_ts": now + 1000, "title": "b"}]
        self.assertEqual(self.eng.next_run("epic", now), now + 1000 + EPIC_LAG)

    def test_epic_never_schedules_in_the_past_and_falls_back_without_data(self):
        now = 1_000_000.0
        self.eng.data["epic_cur"] = [{"end_ts": now + 10, "title": "a"}]
        self.assertGreaterEqual(self.eng.next_run("epic", now), now + 60)
        self.eng.data["epic_cur"], self.eng.data["epic_up"] = [], []
        nxt = self.eng.next_run("epic", now)
        self.assertLess(nxt, now + 30 * 60)                                      # مفيش معلومة: فحص دوري عادي

    def test_other_sources_keep_the_regular_interval(self):
        now = 1_000_000.0
        nxt = self.eng.next_run("deals", now)
        self.assertTrue(now + 3000 < nxt < now + 4200)

    def test_loot_is_off_by_default_and_feeds_on(self):
        self.assertFalse(self.eng.enabled("loot"))
        self.assertTrue(self.eng.enabled("feeds"))
        storage.put("sources", {"loot": True})
        self.assertTrue(self.eng.enabled("loot"))

    def test_run_due_sets_epic_safety_poll_and_reminder_time(self):
        t = time.time()
        end = datetime.fromtimestamp(t + 20 * 3600, timezone.utc)
        epic = [{"id": "e", "title": "Soon", "price": 10.0, "url": "u", "image": None, "end": end, "start": None}]
        with patch(api, epic_free=lambda: (epic, []), steam_free=lambda: [], cheap_deals=lambda: [], historic_lows=lambda ids: {},
                   refresh_stores=lambda: "1"), patch(giveaways, fetch=lambda loot=False: ([], False)), \
                patch(steamstore, fetch=lambda: ({}, False)):
            self.eng.run_due(force_all=True)
        self.assertAlmostEqual(self.eng.src["epic"]["next"], t + EPIC_SAFETY, delta=30)       # مش كل 20 دقيقة
        self.assertAlmostEqual(self.eng.next_remind, t + 14 * 3600, delta=30)                # 20 ساعة - 6 ساعات تذكير


class TestReminders(Base):
    def setUp(self):
        super().setUp()
        self.n = Notifier()
        self.eng = Engine(self.n)
        self.now = 1_000_000.0

    def put(self, *games):
        self.eng.data["giveaways"] = [dict(g) for g in games]

    def test_fires_once_when_inside_the_window(self):
        self.put(free_game("Hades II", end=self.now + 3 * 3600))
        out = []
        nxt = self.eng._remind(self.now, out)
        self.assertEqual(len(out), 1)
        self.assertIn("Hades II", out[0][1])
        self.assertIn("فاضل", out[0][1])
        self.assertIsNone(nxt)
        out = []
        self.eng._remind(self.now + 60, out)
        self.assertEqual(out, [])                                                # مبيتكررش

    def test_returns_the_time_of_the_next_reminder(self):
        self.put(free_game("Later", end=self.now + 20 * 3600), free_game("Even Later", end=self.now + 40 * 3600))
        out = []
        nxt = self.eng._remind(self.now, out)
        self.assertEqual(out, [])
        self.assertEqual(nxt, self.now + 14 * 3600)                              # 20 ساعة - 6 ساعات تذكير

    def test_skips_claimed_owned_expired_and_unknown_end(self):
        storage.put("claimed", ["Epic:claimedgame"])
        storage.put("owned_titles", ["Owned One"])
        storage.put("owned", [777])
        self.put(free_game("Claimed Game", end=self.now + 3600), free_game("Owned One", end=self.now + 3600),
                 free_game("Steam Owned", end=self.now + 3600, store="Steam", app=777),
                 free_game("Expired", end=self.now - 10), free_game("Forever", end=None))
        out = []
        self.eng._remind(self.now, out)
        self.assertEqual(out, [])

    def test_disabled_by_zero_hours_or_notify_off(self):
        self.put(free_game("Soon", end=self.now + 3600))
        storage.put("remind_hours", 0)
        out = []
        self.assertIsNone(self.eng._remind(self.now, out))
        self.assertEqual(out, [])
        storage.put("remind_hours", 6)
        storage.put("notify_free", False)
        self.assertIsNone(self.eng._remind(self.now, out))
        self.assertEqual(out, [])

    def test_run_due_delivers_reminder_without_any_network(self):
        end = time.time() + 2 * 3600
        self.put(free_game("Last Chance", end=end))
        for s in self.eng.src.values():                                          # كل المصادر مش مستحقة: يعني مفيش نت
            s["next"] = time.time() + 99999
        self.eng.run_due()
        self.assertEqual(len(self.n.sent), 1)
        self.assertIn("Last Chance", self.n.sent[0][1])
        self.eng.run_due()
        self.assertEqual(len(self.n.sent), 1)


class TestOwnership(Base):
    def setUp(self):
        super().setUp()
        self.eng = Engine(Notifier())

    def test_title_match_is_exact_after_normalising(self):
        self.eng.set_owned_titles(["Hades II", "  ", "the witcher 3", "Hades II"])
        self.assertEqual(storage.get("owned_titles"), ["Hades II", "the witcher 3"])
        own = self.eng.owned_pred()
        self.assertTrue(own({"title": "HADES  II"}))
        self.assertTrue(own({"title": "The Witcher 3"}))
        self.assertFalse(own({"title": "Hades"}))                                # مش تطابق جزئي
        self.assertFalse(own({"title": "Hades II: Remix"}))
        storage.put("owned", [42])
        self.assertTrue(self.eng.owned_pred()({"title": "Whatever", "app": 42}))

    def test_owned_games_are_flagged_in_state_and_skipped_for_wishlist_lookup(self):
        self.eng.data["deals"] = [{"id": "d", "game_id": "1", "title": "Cyberpunk 2077", "sale": 10.0, "normal": 50.0, "savings": 80.0,
                                   "store": "GOG", "image": None, "url": "u", "metacritic": 0, "rating": 0, "app": None}]
        self.assertFalse(self.eng.state()["deals"][0]["owned"])
        self.eng.add_owned_title("cyberpunk 2077")
        st = self.eng.state()
        self.assertTrue(st["deals"][0]["owned"])
        self.assertEqual(st["owned_titles_n"], 1)
        self.eng.add_owned_title("Cyberpunk 2077")                                # من غير تكرار
        self.assertEqual(len(storage.get("owned_titles")), 1)

    def test_owned_game_gets_no_deal_alert(self):
        storage.put("seeded", True)
        self.eng.add_owned_title("Big Sale Game")
        msgs = []
        d = {"id": "x", "game_id": "5", "title": "Big Sale Game", "sale": 3.0, "normal": 60.0, "savings": 95.0, "store": "GOG", "app": None}
        self.eng._deal_alerts([d], {}, self.eng.owned_pred(), msgs)
        self.assertEqual(msgs, [])


class TestPriceHistory(Base):
    def test_keeps_lowest_price_per_day_and_orders_by_day(self):
        day = 86400.0
        lt = time.localtime(time.time() - 3 * day)
        t0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 12, 0, 0, 0, 0, -1))
        db.log_prices([("77", 10.0, 50.0, "Steam")], t0)
        db.log_prices([("77", 8.0, 50.0, "GOG"), ("77", 9.0, 50.0, "Steam")], t0 + 60)   # نفس اليوم: بنحتفظ بالأرخص
        db.log_prices([("77", 12.0, 50.0, "Steam")], t0 + day)
        db.log_prices([("", 1.0, 1.0, "x")], t0)                                          # من غير مفتاح: بيتتجاهل
        h = db.price_history("77")
        self.assertEqual([p for _, p, _ in h], [8.0, 12.0])
        self.assertEqual(h[0][2], "GOG")
        self.assertLess(h[0][0], h[1][0])
        self.assertEqual(db.price_history("nope"), [])

    def test_old_rows_are_pruned(self):
        db.log_prices([("1", 5.0, 9.0, "Steam")], time.time() - 500 * 86400)
        db.log_prices([("2", 5.0, 9.0, "Steam")], time.time())
        self.assertEqual(db.price_history("1"), [])
        self.assertEqual(len(db.price_history("2")), 1)


class TestSmallPieces(Base):
    def test_loot_parse_accepts_dlc_type(self):
        rows = [{"id": 1, "title": "Cool Pack (Loot)", "type": "DLC", "status": "Active", "platforms": "PC, Steam", "end_date": "N/A",
                 "worth": "$4.99", "open_giveaway_url": "https://x/1", "image": "https://i/1.jpg", "instructions": "get it"}]
        self.assertEqual(giveaways.parse(rows), [])                              # العادي بيتجاهل DLC
        out = giveaways.parse(rows, any_type=True)
        self.assertEqual((out[0]["title"], out[0]["store"], out[0]["normal"]), ("Cool Pack", "Steam", 4.99))

    def test_telegram_detect_finds_chats_newest_first(self):
        orig = api.get_json
        api.get_json = lambda url, timeout=12: {"ok": True, "result": [
            {"update_id": 1, "message": {"chat": {"id": 111, "first_name": "Ali", "last_name": "H"}}},
            {"update_id": 2, "message": {"chat": {"id": 111, "first_name": "Ali"}}},
            {"update_id": 3, "channel_post": {"chat": {"id": -100222, "title": "Deals Channel"}}}]}
        try:
            token = "123456789:" + "a" * 35
            chats = notify.telegram_detect(token)
        finally:
            api.get_json = orig
        self.assertEqual(chats, [{"id": "-100222", "name": "Deals Channel"}, {"id": "111", "name": "Ali"}])
        with self.assertRaises(api.ApiError):
            notify.telegram_detect("bad token")


class TestServerV4(Base):
    def setUp(self):
        super().setUp()
        self.eng = Engine(Notifier())
        self.eng.sync_steam_bg = lambda: True
        self.srv = Server(self.eng, Notifier(), port=0).start()

    def tearDown(self):
        self.srv.stop()
        super().tearDown()

    def call(self, method, path, body=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.srv.port}{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("X-Token", self.srv.token)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_state_has_new_fields(self):
        _, st = self.call("GET", "/api/state")
        for k in ("usage", "loot", "feeds", "owned_titles_n", "next_remind"):
            self.assertIn(k, st)
        for k in ("remind_hours", "egp_rate", "theme", "stores_on"):
            self.assertIn(k, st["settings"])
        self.assertIn("loot", st["sources"])
        self.assertIn("feeds", st["sources"])
        self.assertEqual(len(st["feeds"]["presets"]), 2)

    def test_deal_in_state_carries_verdict(self):
        self.eng.data["deals"] = [{"id": "d", "game_id": "1", "title": "T", "sale": 5.0, "normal": 50.0, "savings": 90.0, "store": "Steam",
                                   "image": None, "url": "u", "metacritic": 85, "rating": 0, "app": None}]
        self.eng.data["lows"] = {"1": 5.0}
        _, st = self.call("GET", "/api/state")
        self.assertEqual(st["deals"][0]["verdict"]["level"], "buy")

    def test_settings_validation(self):
        code, _ = self.call("POST", "/api/settings", {"remind_hours": 99, "egp_rate": "49.5", "theme": "dark"})
        self.assertEqual(code, 200)
        self.assertEqual((storage.get("remind_hours"), storage.get("egp_rate"), storage.get("theme")), (48, 49.5, "dark"))
        self.call("POST", "/api/settings", {"theme": "neon", "egp_rate": -5})
        self.assertEqual((storage.get("theme"), storage.get("egp_rate")), ("dark", 0.0))
        api.ALL_STORES.clear()
        api.ALL_STORES.update({"1": "Steam", "99": "Other"})
        self.call("POST", "/api/settings", {"stores_on": ["1", "99", "5", "x"]})
        self.assertEqual(storage.get("stores_on"), ["1", "99"])

    def test_owned_titles_roundtrip_and_mark_adds_title(self):
        self.assertEqual(self.call("POST", "/api/owned/set", {"titles": ["A Game", "B Game", "a  game"]})[1]["n"], 2)
        self.assertEqual(self.call("GET", "/api/owned")[1]["titles"], ["A Game", "B Game"])
        self.call("POST", "/api/mark", {"kind": "claimed", "id": "Epic:hades2", "amount": 25, "title": "Hades II"})
        self.assertIn("Hades II", storage.get("owned_titles"))

    def test_feed_add_validates_and_removes(self):
        self.assertEqual(self.call("POST", "/api/feeds/add", {"url": "http://localhost/x"})[0], 400)
        orig = feeds.fetch
        feeds.fetch = lambda url: (_ for _ in ()).throw(api.ApiError("ده مش Feed صالح"))
        try:
            code, j = self.call("POST", "/api/feeds/add", {"url": "https://ok.example/page"})
        finally:
            feeds.fetch = orig
        self.assertEqual(code, 400)
        self.assertIn("مش Feed", j["error"])
        feeds.fetch = lambda url: (feeds.parse(RSS), False)
        try:
            self.assertEqual(self.call("POST", "/api/feeds/add", {"url": "https://ok.example/rss", "name": "Blog", "keywords": "free"})[0], 200)
            self.assertEqual(self.call("POST", "/api/feeds/add", {"url": "https://ok.example/rss"})[0], 400)      # متكرر
        finally:
            feeds.fetch = orig
        self.assertEqual(storage.get("feeds")[0]["name"], "Blog")
        self.call("POST", "/api/feeds/remove", {"url": "https://ok.example/rss"})
        self.assertEqual(storage.get("feeds"), [])

    def test_price_history_endpoint(self):
        db.log_prices([("77", 7.5, 30.0, "GOG")])
        self.eng.data["lows"]["77"] = 6.0
        _, j = self.call("GET", "/api/price?gid=77")
        self.assertEqual(j["points"][0]["p"], 7.5)
        self.assertEqual(j["low"], 6.0)
        self.assertEqual(self.call("GET", "/api/price")[0], 400)

    def test_open_many_rejects_non_http_links(self):
        self.assertEqual(self.call("POST", "/api/open_many", {"urls": ["javascript:alert(1)", "file:///etc/passwd"]})[0], 400)

    def test_telegram_detect_endpoint(self):
        orig = notify.telegram_detect
        notify.telegram_detect = lambda token: [{"id": "5", "name": "Me"}]
        try:
            self.assertEqual(self.call("POST", "/api/telegram/detect", {"token": "123456789:" + "a" * 35})[1]["chats"][0]["id"], "5")
            notify.telegram_detect = lambda token: []
            self.assertEqual(self.call("POST", "/api/telegram/detect", {})[0], 400)
        finally:
            notify.telegram_detect = orig

    def test_stores_endpoint(self):
        api.ALL_STORES.clear()
        api.ALL_STORES.update({"1": "Steam", "99": "Other"})
        storage.put("store_cache", {"ts": time.time(), "all": {"1": "Steam", "99": "Other"}, "trusted": {"1": "Steam"}})
        api.STORES.clear()
        api.STORES.update({"1": "Steam"})
        _, j = self.call("GET", "/api/stores")
        self.assertEqual([(s["id"], s["trusted"], s["on"]) for s in j["stores"]], [("1", True, True), ("99", False, False)])


if __name__ == "__main__":
    unittest.main()
