"""Офлайн-тесты: парсеры, поиск диапазона и перебор на «фейковом сайте», мониторинг.

Запуск:  python kleinanzeigen_bot.py --selftest    или    python -m unittest discover tests
"""
import json
import random
import re
import sys
import time
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import kleinanzeigen_bot as kb  # noqa: E402

CFG = dict(kb.DEFAULT_CONFIG, requests_per_second=1000, workers=4, chunk_size=50, max_retries=2,
           locate_max_requests=800, boundary_precision=30, seed_anchors=[], recheck_delay_seconds=0)

PROFILE_HTML = """<html><head><title>Bestandsliste von Manuela | kleinanzeigen</title></head><body>
<section class="userprofile">
  <div class="userprofile-vip">
    <h2 class="userprofile--name"><span class="sr-only">Profil von</span> Manuela </h2>
    <span>Privater Nutzer</span> <span>Aktiv seit 08.02.2017</span>
    <div class="userbadges"><span>TOP</span> <span>Zufriedenheit</span>
      <span>Besonders freundlich</span></div>
    <span>12 Anzeigen online / 40 gesamt</span> <span>3 Follower</span>
  </div>
</section>
<ul id="srchrslt-adtable">
  <li><article class="aditem" data-adid="2712345678" data-href="/s-anzeige/fahrrad/2712345678-217-1234">
    <h2><a class="ellipsis" href="/s-anzeige/fahrrad/2712345678-217-1234">Fahrrad sehr zuverlässig</a></h2>
    <p class="aditem-main--middle--price-shipping--price">50 € VB</p></article></li>
  <li><article class="aditem" data-adid="2799999999">
    <a href="/s-anzeige/lampe/2799999999-80-5555">Lampe</a></article></li>
</ul></body></html>"""


class FakeSite:
    """ID растут вместе с датой регистрации; ~40% ID пустые; часть запросов падает с ошибкой."""

    def __init__(self, start_id=40_000_000, per_day=3000, days=400, base=date(2016, 6, 1), seed=1,
                 error_rate=0.05):
        self.start_id, self.per_day, self.days, self.base = start_id, per_day, days, base
        self.rnd = random.Random(seed)
        self.error_rate = error_rate
        self.special = {}
        self.calls = 0
        self.lock = threading.Lock()
        self.gate = None          # threading.Event: пока не открыт, запросы «висят» (для тестов параллельности)

    def date_of(self, uid):
        if uid < self.start_id or uid >= self.start_id + self.per_day * self.days:
            return None
        return self.base + timedelta(days=(uid - self.start_id) // self.per_day)

    def exists(self, uid):
        return uid in self.special or (self.date_of(uid) is not None and (uid * 2654435761) % 10 >= 4)

    def ids_on(self, d):
        first = self.start_id + (d - self.base).days * self.per_day
        return [u for u in range(first, first + self.per_day) if self.exists(u)]

    def get(self, uid, stop=None):
        while self.gate is not None and not self.gate.is_set():
            if stop is not None and stop.is_set():
                return kb.FetchResult("error", error="stopped")
            time.sleep(0.005)
        with self.lock:
            self.calls += 1
            fail = self.rnd.random() < self.error_rate
        if stop is not None and stop.is_set():
            return kb.FetchResult("error", error="stopped")
        if fail:
            return kb.FetchResult("error", http_code=403, error="HTTP 403")
        if not self.exists(uid):
            return kb.FetchResult("missing", http_code=404)
        prof = self.special.get(uid) or kb.Profile(uid, name=f"user{uid}", aktiv_seit=self.date_of(uid),
                                                   badges={"satisfaction": "OK Zufriedenheit"})
        return kb.FetchResult("ok", profile=prof, http_code=200)


def anchors(tmp, pairs):
    store = kb.AnchorStore(Path(tmp) / "a.txt")
    for uid, d in pairs:
        store.add(uid, d)
    return store


class TestParsing(unittest.TestCase):
    def test_dates(self):
        self.assertEqual(kb.parse_date("08.02.2017"), date(2017, 2, 8))
        self.assertEqual(kb.parse_date("Aktiv seit 8/2/17"), date(2017, 2, 8))
        self.assertIsNone(kb.parse_date("31.02.2017"))

    def test_badges(self):
        self.assertEqual(kb.detect_badges("TOP Zufriedenheit Besonders freundlich Sehr zuverlässig"),
                         {"satisfaction": "TOP Zufriedenheit", "friendliness": "Besonders freundlich",
                          "reliability": "Sehr zuverlässig"})
        self.assertEqual(kb.detect_badges("NAJA\nZufriedenheit  zuverlassig"),
                         {"satisfaction": "Naja Zufriedenheit", "reliability": "Zuverlässig"})
        self.assertEqual(kb.detect_badges("top, sehr freundlich", shorthand=True),
                         {"satisfaction": "TOP Zufriedenheit", "friendliness": "Sehr freundlich"})
        self.assertEqual(kb.detect_badges("freundliche Grüße"), {})

    def test_names(self):
        self.assertTrue(kb.names_equal("Jürgen ", "juergen"))
        self.assertTrue(kb.names_equal("Jürgen", "Jurgen"))
        self.assertFalse(kb.names_equal("Manuela", "Manuel"))

    def test_profile_html(self):
        p = kb.parse_profile_html(PROFILE_HTML, 123)
        self.assertEqual(p.name, "Manuela")
        self.assertEqual(p.aktiv_seit, date(2017, 2, 8))
        # «sehr zuverlässig» из названия объявления НЕ должно стать плашкой
        self.assertEqual(p.badges, {"satisfaction": "TOP Zufriedenheit", "friendliness": "Besonders freundlich"})
        self.assertEqual((p.online_ads, p.total_ads, p.followers), (12, 40, 3))
        self.assertEqual(set(p.listings), {"2712345678", "2799999999"})
        self.assertEqual(p.listings["2712345678"]["price"], "50 € VB")
        self.assertTrue(p.listings["2799999999"]["url"].startswith("https://www.kleinanzeigen.de/s-anzeige/"))

    def test_target_text_formats(self):
        t = kb.parse_target_text("Имя: Manuela\nДата регистрации: 08.02.2017\nПлашки: TOP Zufriedenheit, "
                                 "Besonders freundlich\nПодписчики: 3\nОбъявления онлайн: -")
        self.assertEqual((t.name, t.aktiv_seit, t.followers, t.online_ads), ("Manuela", date(2017, 2, 8), 3, None))
        self.assertEqual(t.badges["friendliness"], "Besonders freundlich")
        t = kb.parse_target_text("vondeliasa\n08.02.2017\nnaja\n-\n5")
        self.assertEqual((t.name, t.badges, t.online_ads), ("vondeliasa", {"satisfaction": "Naja Zufriedenheit"}, 5))
        t = kb.parse_target_text("Manuela 08.02.2017 top, sehr zuverlässig")
        self.assertEqual(t.badges, {"satisfaction": "TOP Zufriedenheit", "reliability": "Sehr zuverlässig"})
        self.assertIsNone(kb.parse_target_text("привет"))
        # повторно отправленный ответ бота тоже понимается
        same = kb.parse_target_text("Понял так:\n" + t.summary())
        self.assertEqual(same.badges, t.badges)

    def test_ocr_text(self):
        text = "kleinanzeigen\n\nManuela\nPrivater Nutzer · Aktiv seit 08.02.2017\nTOP\nZufriedenheit\n" \
               "Besonders\nfreundlich\n12 Anzeigen online / 40 gesamt\n3 Follower"
        name, d, badges, followers, online = kb.parse_ocr_text(text)
        self.assertEqual((name, d, followers, online), ("Manuela", date(2017, 2, 8), 3, 12))
        self.assertEqual(badges, {"satisfaction": "TOP Zufriedenheit", "friendliness": "Besonders freundlich"})


class TestLocator(unittest.TestCase):
    def check(self, site, store, target):
        loc = kb.RangeLocator(site, store, CFG)
        first, last = loc.locate(target)
        real = site.ids_on(target)
        self.assertLessEqual(first, real[0], "потерян начальный ID дня")
        self.assertGreaterEqual(last, real[-1], "потерян конечный ID дня")
        extra = (last - first + 1) - (real[-1] - real[0] + 1)
        self.assertLess(extra, 400, f"слишком широкий диапазон (+{extra})")
        self.assertLess(loc.requests, CFG["locate_max_requests"])
        return loc

    def test_anchor_far_above(self):
        site = FakeSite()
        with tempfile.TemporaryDirectory() as tmp:
            self.check(site, anchors(tmp, [(site.start_id + 300 * 3000 + 17, site.date_of(site.start_id + 300 * 3000 + 17))]),
                       date(2016, 8, 20))

    def test_anchor_far_below_with_wrong_rate(self):
        site = FakeSite(per_day=9000, days=200)   # реальная скорость ~3x ниже users_per_day из конфига
        cfg_rate = dict(CFG, users_per_day=25000)
        with tempfile.TemporaryDirectory() as tmp:
            store = anchors(tmp, [(site.start_id + 5, site.base)])
            loc = kb.RangeLocator(site, store, cfg_rate)
            target = date(2016, 11, 3)
            first, last = loc.locate(target)
            real = site.ids_on(target)
            self.assertLessEqual(first, real[0])
            self.assertGreaterEqual(last, real[-1])

    def test_bracketing_anchors_and_learning(self):
        site = FakeSite()
        with tempfile.TemporaryDirectory() as tmp:
            store = anchors(tmp, [(site.start_id + 10 * 3000 + 1, site.date_of(site.start_id + 10 * 3000 + 1)),
                                  (site.start_id + 390 * 3000 + 1, site.date_of(site.start_id + 390 * 3000 + 1))])
            before = len(store)
            self.check(site, store, date(2017, 3, 1))
            self.assertEqual(len(store), before, "поиск диапазона не засоряет базу дат")

    def test_empty_anchors(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(kb.LocateError):
                kb.RangeLocator(FakeSite(), kb.AnchorStore(Path(tmp) / "x.txt"), CFG).locate(date(2017, 1, 1))


class TestScanner(unittest.TestCase):
    def run_scan(self, site, target, cfg=CFG, first=None, last=None):
        d = target.aktiv_seit
        ids = site.ids_on(d)
        job = kb.Job(target=target.to_dict(), first=first or ids[0] - 10, last=last or ids[-1] + 10)
        found = []
        sc = kb.Scanner(site, cfg, threading.Event(), threading.Event(), found.append, lambda: None)
        sc.run(job)
        return job, found

    def test_finds_exact_and_conflict(self):
        site = FakeSite(error_rate=0.1)
        d = date(2016, 9, 9)
        ids = site.ids_on(d)
        target = kb.Target("Manuela", d, {"satisfaction": "TOP Zufriedenheit", "friendliness": "Besonders freundlich"})
        site.special[ids[100]] = kb.Profile(ids[100], "Manuela", d, {"satisfaction": "OK Zufriedenheit"})
        site.special[ids[1500]] = kb.Profile(ids[1500], "manuela", d, dict(target.badges), followers=3)
        job, found = self.run_scan(site, target)
        levels = {m["user_id"]: m["level"] for m in job.matches}
        self.assertEqual(levels, {ids[100]: "conflict", ids[1500]: "exact"})
        # 10% запросов падает (у фейка нет повторов): такие ID не теряются, а ждут медленной перепроверки
        self.assertGreater(len(job.error_ids), 0)
        self.assertEqual(job.checked + len(job.error_ids), job.total)

    def test_scans_to_the_end_and_reports_every_match(self):
        site = FakeSite(error_rate=0)
        d = date(2016, 9, 9)
        ids = site.ids_on(d)
        target = kb.Target("Manuela", d, {})
        for i in (10, 900, len(ids) - 3):
            site.special[ids[i]] = kb.Profile(ids[i], "Manuela", d, {})
        job, found = self.run_scan(site, target)
        self.assertEqual(job.cursor, job.last + 1, "перебор идёт до конца, а не до первого совпадения")
        self.assertEqual([m.user_id for m in found], [ids[10], ids[900], ids[-3]], "уведомление о каждом")

    def test_partial_when_badge_unknown_or_name_fuzzy(self):
        d = date(2017, 2, 8)
        t = kb.Target("vondeliasa", d, {"satisfaction": "Naja Zufriedenheit"})
        self.assertEqual(kb.match_profile(t, kb.Profile(1, "vondeliasa", d, {})).level, "partial")
        self.assertEqual(kb.match_profile(t, kb.Profile(1, "vondelisa", d, {"satisfaction": "Naja Zufriedenheit"})).level,
                         "partial")
        self.assertIsNone(kb.match_profile(t, kb.Profile(1, "vondeliasa", date(2017, 2, 9), {})))
        self.assertIsNone(kb.match_profile(t, kb.Profile(1, "peter", d, {})))


def wait_for(cond, what, timeout=10.0):
    """Ждёт условия (поиски идут в потоках)."""
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError(f"не дождались: {what}")


class FakeTG:
    """Запоминает, что бот отправил/отредактировал; кнопки последнего экрана — в self.buttons."""

    def __init__(self):
        self.sent, self.edits, self.deleted, self.buttons, self.keyboards = [], [], [], [], []
        self.next_id = 100

    def send(self, chat_id, text, buttons=None, keyboard=None):
        self.sent.append(kb.to_html(text))              # как увидит Telegram: имена — ссылки
        self.buttons = buttons or []
        if keyboard:
            self.keyboards.append(keyboard)
        self.next_id += 1
        return self.next_id

    def edit(self, chat_id, message_id, text, buttons=None):
        self.edits.append(kb.to_html(text))
        self.buttons = buttons or []

    def delete(self, chat_id, message_id):
        self.deleted.append(message_id)

    files = None

    def send_document(self, chat_id, filename, data, caption="", mime="text/html"):
        if self.files is None:
            self.files = []
        self.files.append((filename, data.decode("utf-8"), caption))
        self.next_id += 1
        return self.next_id

    def call(self, *a, **k):
        return {}

    @property
    def last(self):
        return (self.edits + self.sent)[-1] if not self._last_was_edit else self.edits[-1]

    _last_was_edit = False

    def data(self, text_part):
        """callback_data кнопки, в подписи которой есть text_part."""
        for row in self.buttons:
            for b in row:
                if text_part in b["text"]:
                    return b["callback_data"]
        raise AssertionError(f"нет кнопки «{text_part}» среди {[b['text'] for r in self.buttons for b in r]}")


class TestMonitor(unittest.TestCase):
    def test_baseline_new_and_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = kb.Bot(dict(CFG, data_dir=tmp, allowed_chat_ids=["1"], telegram_token="x"))
            bot.tg = FakeTG()
            pages = []

            class F:
                def get(self, uid, stop=None):
                    return pages.pop(0)

            bot.fetcher = F()

            def page(ad_ids):
                listings = {a: {"title": f"Ad {a}", "url": f"u/{a}", "price": ""} for a in ad_ids}
                return kb.FetchResult("ok", profile=kb.Profile(5, "Manuela", listings=listings))

            bot.state["watch"]["5"] = {"name": "", "seen": None, "next": 0, "fails": 0}
            pages += [page(["1", "2"]), kb.FetchResult("error", error="HTTP 403"), page(["1", "3"]), page(["1", "2", "3"])]
            msgs = [bot.check_watch("5") for _ in range(4)]
            self.assertIn("2 объявл. — дальше только новые", msgs[0][0])            # первый раз — без спама
            self.assertEqual(msgs[1], [])                              # ошибка не сбрасывает «виденные»
            self.assertEqual(len(msgs[2]), 1)
            self.assertIn("Ad 3", msgs[2][0])
            self.assertEqual(msgs[3], [])                              # «2» вернулось — не новое


if __name__ == "__main__":
    unittest.main()


# =====================================================================
# Реальные страницы и скриншоты (tests/samples)
# =====================================================================
SAMPLES = Path(__file__).resolve().parent / "samples"

REAL_PAGES = {
    # user_id: (имя, дата, плашки, подписчики)
    64785484: ("Sally & Patrick", date(2019, 6, 16),
               {"satisfaction": "TOP Zufriedenheit", "friendliness": "Besonders freundlich",
                "reliability": "Besonders zuverlässig"}, 6),
    43061549: ("Alex", date(2016, 10, 25),
               {"satisfaction": "TOP Zufriedenheit", "friendliness": "Freundlich", "reliability": "Zuverlässig"}, None),
    43538220: ("Christian", date(2016, 11, 16),
               {"satisfaction": "TOP Zufriedenheit", "friendliness": "Freundlich",
                "reliability": "Sehr zuverlässig"}, 7),
    53898451: ("Linda Kglhd", date(2018, 3, 3),
               {"satisfaction": "TOP Zufriedenheit", "friendliness": "Sehr freundlich",
                "reliability": "Sehr zuverlässig"}, None),
    26402834: ("IBV Verwaltung", date(2014, 12, 1), {}, 1151),
    164857427: ("Noah", date(2026, 7, 23), {}, None),
}

# сырой вывод Tesseract 5 (deu+eng) по присланным скриншотам — чтобы тест работал и без Tesseract
OCR_RAW = {
    "screen_willi.png": "Willi\n\n0 Anzeigen online f=] Verkaufsübersicht >\nDeine Einnahmen über unser "
                        "Bezahlsystem\n\nA Privater Nutzer N Aktiv seit 01.11.2024 ©",
    "screen_arne.png": "Arne Schwarzmann\nAS 2 Anzeigen online / 138 gesamt Verkaufsübersicht\n\nDeine Einnahmen "
                       "über unser Bezahlsystem\n© TOP Zufriedenheit db Zuverlässig\n\n[FE] Zum Immobilien-Profil |NEU\n"
                       "= Prasentiere dich optimal für dein neues Zuhause\n\nA Privater Nutzer N Aktiv seit 05.03.2016 "
                       "[0) 7 6 Folge ich, 4 Follower",
    "screen_privat.png": "Privat\n\n39 Anzeigen online / 231 gesamt f=] Verkaufsubersicht >\nDeine Einnahmen über "
                         "unser Bezahlsystem\n\n@ TOP Zufriedenheit ‚& Freundlich\n\n& Sehr zuverlässig\n\nA Privater "
                         "Nutzer N Aktiv seit 17.08.2010 © Antwortet in der Regel innerhalb von 3 Stunden % 1 Folge "
                         "ich, 5 Follower",
}
OCR_EXPECTED = {
    "screen_willi.png": ("Willi", date(2024, 11, 1), {}, None, 0),
    "screen_arne.png": ("Arne Schwarzmann", date(2016, 3, 5),
                        {"satisfaction": "TOP Zufriedenheit", "reliability": "Zuverlässig"}, 4, 2),
    "screen_privat.png": ("Privat", date(2010, 8, 17),
                          {"satisfaction": "TOP Zufriedenheit", "friendliness": "Freundlich",
                           "reliability": "Sehr zuverlässig"}, 5, 39),
}


class TestRealPages(unittest.TestCase):
    def test_profiles(self):
        for uid, (name, d, badges, followers) in REAL_PAGES.items():
            with self.subTest(uid=uid):
                p = kb.parse_profile_html((SAMPLES / f"profile_{uid}.html").read_text(encoding="utf-8"), uid)
                self.assertEqual((p.name, p.aktiv_seit, p.badges, p.followers, p.page_user_id),
                                 (name, d, badges, followers, uid))
                self.assertTrue(p.listings, "объявления должны находиться")
                for ad_id, ad in p.listings.items():
                    self.assertTrue(ad["title"] and ad["url"].startswith("https://www.kleinanzeigen.de/s-anzeige/"))
                    self.assertIn(ad_id, ad["url"])
                self.assertTrue(kb.looks_like_profile(p and (SAMPLES / f"profile_{uid}.html").read_text(encoding="utf-8")))

    def test_level_fallback_when_label_missing(self):
        html = ('<div class="profile-userbadges"><button data-badge-name="friendliness" data-badge-level="1"></button>'
                '<button data-badge-name="reliability" data-badge-level="2"></button></div>Aktiv seit 01.01.2020')
        self.assertEqual(kb.parse_profile_html(html, 1).badges,
                         {"friendliness": "Sehr freundlich", "reliability": "Besonders zuverlässig"})

    def test_target_from_screenshot_matches_page(self):
        """Скрин → цель → сравнение с HTML той же «формы» даёт точное совпадение."""
        page = kb.parse_profile_html((SAMPLES / "profile_43538220.html").read_text(encoding="utf-8"), 43538220)
        target = kb.parse_target_text("Christian\n16.11.2016\nTOP, Freundlich, Sehr zuverlässig")
        self.assertEqual(kb.match_profile(target, page).level, "exact")
        wrong = kb.parse_target_text("Christian\n16.11.2016\nTOP, Sehr freundlich")
        self.assertEqual(kb.match_profile(wrong, page).level, "conflict")

    def test_anchor_file_from_repo(self):
        store = kb.AnchorStore(Path(tempfile.mkdtemp()) / "x.txt", extra_files=kb.LEGACY_ANCHOR_FILES)
        items = store.items()
        self.assertGreaterEqual(len(items), 160)
        dates = [d for _, d in items]
        self.assertEqual(dates, sorted(dates), "в known_accounts ID и даты должны расти вместе")


class TestRealOCR(unittest.TestCase):
    def test_recorded_ocr_text(self):
        for fname, expected in OCR_EXPECTED.items():
            with self.subTest(fname=fname):
                self.assertEqual(kb.parse_ocr_text(OCR_RAW[fname]), expected)

    def test_initials_never_become_name(self):
        self.assertEqual(kb.parse_ocr_text("AS\nArne Schwarzmann\nAS\n2 Anzeigen online\nAktiv seit 05.03.2016")[0],
                         "Arne Schwarzmann")
        self.assertEqual(kb.parse_ocr_text("W\nWilli\n0 Anzeigen online\nAktiv seit 01.11.2024")[0], "Willi")

    def test_real_tesseract(self):
        try:
            import pytesseract
            pytesseract.get_tesseract_version()
        except Exception:
            self.skipTest("Tesseract не установлен")
        for fname, expected in OCR_EXPECTED.items():
            with self.subTest(fname=fname):
                text = kb.ocr_image((SAMPLES / fname).read_bytes())
                self.assertEqual(kb.parse_ocr_text(text)[:3], expected[:3])


# =====================================================================
# Кнопочный интерфейс бота — сценарий целиком
# =====================================================================
class UIBase(unittest.TestCase):
    """Бот с фейковым сайтом и фейковым Telegram + помощники «написать», «нажать»."""
    CHAT = "42"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.site = FakeSite(error_rate=0.02)
        anchor = self.site.start_id + 350 * 3000 + 3
        cfg_path = Path(self.tmp.name) / "config.json"
        cfg_path.write_text('{"telegram_token": "x"}', encoding="utf-8")
        self.bot = kb.Bot(dict(CFG, data_dir=self.tmp.name, allowed_chat_ids=[self.CHAT], telegram_token="x",
                               seed_anchors=[[anchor, kb.fmt_date(self.site.date_of(anchor))]]), cfg_path)
        self.bot.anchors = kb.AnchorStore(Path(self.tmp.name) / "a.txt", self.bot.cfg["seed_anchors"])
        self.bot.tg = self.tg = FakeTG()
        self.bot.fetcher = self.site
        self.uid = 0

    def tearDown(self):
        if self.site.gate is not None:
            self.site.gate.set()
        threads = [r.thread for r in list(self.bot.runs.values()) if r.thread]
        self.bot.all_runs_action("stop")
        for t in threads:
            t.join(10)
        self.bot.pool.shutdown(wait=True, cancel_futures=True)
        self.tmp.cleanup()

    def text(self, t, **extra):
        self.uid += 1
        self.bot.handle_update({"update_id": self.uid, "message": dict({"chat": {"id": int(self.CHAT)}, "text": t,
                                                                         "message_id": 500 + self.uid}, **extra)})

    def press(self, label):
        self.uid += 1
        data = self.tg.data(label)
        self.bot.handle_update({"update_id": self.uid, "callback_query": {
            "id": "c", "data": data, "message": {"chat": {"id": int(self.CHAT)}, "message_id": 77}}})

    def wait_all(self):
        for _ in range(600):
            if not self.bot.runs:
                return
            time.sleep(0.05)
        self.fail("поиски не закончились")

    def start_search(self, text):
        self.text(text)
        self.uid += 1                                     # нажатие «Искать» на карточке
        self.bot.handle_update({"update_id": self.uid, "callback_query": {
            "id": "c", "data": "c:go", "message": {"chat": {"id": int(self.CHAT)}, "message_id": 77}}})


class TestButtonsUI(UIBase):
    def test_full_search_by_buttons(self):
        d = date(2016, 9, 9)
        ids = self.site.ids_on(d)
        self.site.special[ids[600]] = kb.Profile(ids[600], "Arne Schwarzmann", d,
                                                 {"satisfaction": "TOP Zufriedenheit", "reliability": "Zuverlässig"})
        self.text("/start")
        self.assertEqual(self.tg.keyboards[-1]["keyboard"][0][0]["text"], kb.M_SEARCH)
        self.text(kb.M_SEARCH)
        self.assertIn("Напиши имя", self.tg.sent[-1])
        self.text("Arne  Schwarzmann")
        self.press("2016")
        self.press("Сен")
        self.press("9")                                   # кнопка «9» — 9 сентября
        self.assertIn("Отметь плашки", self.tg.edits[-1])
        self.press("TOP")
        self.press("Zuverlässig")
        self.press("Sehr")                                # Sehr freundlich…
        self.press("✅ Sehr")                             # …и снять обратно
        self.assertIn("TOP Zufriedenheit, Zuverlässig", self.tg.edits[-1])
        self.press("Готово")
        card = self.tg.edits[-1]
        self.assertIn("Arne Schwarzmann", card)
        self.assertIn("09.09.2016", card)
        self.press("Искать")
        self.wait_all()
        everything = "\n".join(self.tg.sent)
        self.assertIn("Поиск #1 запущен", everything)
        self.assertIn("НАЙДЕН ПОЛЬЗОВАТЕЛЬ", everything)
        self.assertIn("Поиск #1 завершён", everything)                   # дошёл до конца
        self.assertIn(str(ids[600]), self.bot.state["watch"])           # единственное точное → мониторинг
        self.assertIn((ids[600], d), self.bot.anchors.items())          # дата найденного — в базу дат
        self.assertEqual(self.bot.runs, {}, "закончившийся поиск забыт")
        state = json.loads((Path(self.tmp.name) / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(set(state), {"offset", "watch", "ui", "searched", "searches"},
                         "на диске: мониторинг, ввод, история поисков и корзина")
        self.assertEqual(state["searches"], [], "поиск закончен — корзина на диске пустая")
        self.assertEqual(state["searched"][0]["found"], [ids[600]])
        self.assertIn("added", state["watch"][str(ids[600])])
        self.assertEqual(state["watch"][str(ids[600])]["aktiv_seit"], "09.09.2016")
        # ID, которые не открылись, ждут медленной перепроверки по кнопке
        left = len(self.bot.leftovers[1]["ids"])
        self.assertGreater(left, 0)
        report = next(t for t in self.tg.sent if "Поиск #1 завершён" in t)
        self.assertIn(f"{left} ID не открылись", report)
        self.text(kb.M_TASKS)
        self.assertIn("ждут перепроверки", self.tg.sent[-1])
        self.press("Перепроверить #1")
        for _ in range(500):
            if self.bot.recheck is None and any("Перепроверка поиска #1" in t for t in self.tg.sent):
                break
            time.sleep(0.01)
        done = next(t for t in self.tg.sent if "Перепроверка поиска #1" in t)
        self.assertIn("Открылись:", done)
        self.assertLessEqual(len(self.bot.leftovers.get(1, {}).get("ids", [])), max(2, left // 10))

    def test_three_in_work_rest_in_basket(self):
        self.site.gate = threading.Event()                # запросы «висят», поиски точно идут одновременно
        for i in range(5):
            self.start_search(f"User{i} 0{i + 1}.10.2016")
        self.assertEqual(len(self.bot.active_runs()), 3, "одновременно — только 3")
        self.assertEqual(len(self.bot.queued_runs()), 2, "остальные — в корзине")
        self.assertIn("Поиск #4 в корзине (1/15)", "\n".join(self.tg.sent))
        for i in range(5, 18):                            # заполняем корзину до 15
            self.start_search(f"More{i} 1{i % 9}.10.2016")
        self.assertEqual(len(self.bot.queued_runs()), 15)
        self.start_search("Overflow 20.10.2016")
        self.assertIn("Корзина полна (15/15)", "\n".join(self.tg.sent))
        self.text(kb.M_TASKS)
        self.assertIn("В работе: 3 из 3", self.tg.sent[-1])
        self.assertIn("Корзина: 15 из 15", self.tg.sent[-1])
        # убрать из корзины и поменять число параллельных кнопкой
        self.press("Убрать из корзины #18")
        self.assertEqual(len(self.bot.queued_runs()), 14)
        self.text(kb.M_TASKS)
        self.press("2 парал.")
        self.assertEqual(self.bot.cfg["parallel_searches"], 2)
        self.press("3 парал.")
        self.site.gate.set()
        self.wait_all()
        self.assertEqual(sum("завершён" in t for t in self.tg.sent), 17, "все из корзины отработали сами")
        self.assertTrue(any("Из корзины в работу" in t for t in self.tg.sent))

    def test_stop_button_and_this_is_him(self):
        d, d2 = date(2016, 10, 1), date(2016, 10, 5)
        ids, ids2 = self.site.ids_on(d), self.site.ids_on(d2)
        self.site.special[ids[50]] = kb.Profile(ids[50], "Willi", d, {})
        hold = threading.Event()                          # «зависание» сайта — поиски точно ещё идут
        self.addCleanup(hold.set)
        orig_get = self.site.get

        def slow(uid, stop=None):
            if threading.current_thread().name.startswith("fetch") and (
                    ids[50] + 400 < uid <= ids[-1] + 100 or ids2[0] + 100 < uid <= ids2[-1] + 100):
                while not hold.is_set():
                    if stop is not None and stop.is_set():
                        return kb.FetchResult("error", error="stopped")
                    time.sleep(0.005)
            return orig_get(uid, stop)

        self.site.get = slow

        def wait_for(cond, what):
            for _ in range(1000):
                if cond():
                    return
                time.sleep(0.01)
            self.fail(f"не дождались: {what}")

        self.start_search("Willi 01.10.2016")
        wait_for(lambda: any("НАЙДЕН" in t for t in self.tg.sent), "уведомление о совпадении")
        note = next(t for t in self.tg.sent if "НАЙДЕН" in t)
        self.assertIn("поиск #1", note)
        self.assertIn("продолжается", note)
        self.start_search("Privat 05.10.2016")
        wait_for(lambda: 2 in self.bot.runs and self.bot.runs[2].job.total, "второй поиск начал перебор")
        self.assertEqual(len(self.bot.active_runs()), 2, "оба поиска идут одновременно")
        for data in (f"j:ok:1:{ids[50]}", "j:stop:2"):    # «✅ Это он» по #1 и «⏹ Стоп» по #2
            self.uid += 1
            self.bot.handle_update({"update_id": self.uid, "callback_query": {
                "id": "c", "data": data, "message": {"chat": {"id": int(self.CHAT)}, "message_id": 77}}})
        self.wait_all()
        everything = "\n".join(self.tg.sent)
        self.assertIn(f"Поиск #1 остановлен: ты подтвердил ID {ids[50]}", everything)
        self.assertIn("Поиск #2 остановлен", everything)
        self.assertIn(str(ids[50]), self.bot.state["watch"])            # подтверждённый → мониторинг

    def test_card_edit_by_buttons(self):
        self.text("Willi 01.10.2016")                     # текстом сразу в карточку
        self.assertIn("Willi", self.tg.sent[-1])
        self.press("📅 Дата")                              # исправить дату кнопками
        self.press("2016")
        self.press("Окт")
        self.press("2")
        self.assertIn("02.10.2016", self.tg.edits[-1])

    def test_monitor_and_proxy_screens(self):
        self.text(kb.M_MONITOR)
        self.press("Добавить")
        self.text("https://www.kleinanzeigen.de/s-bestandsliste.html?userId=40300011")
        self.assertIn("40300011", self.bot.state["watch"])
        self.text(kb.M_MONITOR)
        self.press("⏱")
        self.press("30–60")
        self.assertEqual((self.bot.cfg["monitor_minutes_min"], self.bot.cfg["monitor_minutes_max"]), (30, 60))
        self.text(kb.M_MONITOR)
        self.press("1. ")                                 # открыть карточку аккаунта
        self.assertIn("ID 40300011", self.tg.edits[-1])
        self.press("🗑 Убрать")
        self.assertIn("40300011", self.bot.state["watch"], "сначала спрашивает подтверждение")
        self.press("Да, убрать")
        self.assertNotIn("40300011", self.bot.state["watch"])

        self.text(kb.M_PROXY)
        self.press("Добавить")
        self.text("user:secret@1.2.3.4:5000\n5.6.7.8:1080:u2:p2")      # сразу два прокси
        p1, p2 = "socks5://user:secret@1.2.3.4:5000", "socks5://u2:p2@5.6.7.8:1080"
        self.assertEqual(self.bot.cfg["proxy_urls"], [p1, p2])
        self.assertTrue(self.tg.deleted, "сообщение с паролем должно удаляться")
        self.assertNotIn("secret", self.tg.sent[-1])
        self.assertIn(f"всего до {2 * self.bot.cfg['requests_per_second']}/с", self.tg.sent[-1])  # × 2 прокси
        saved = json.loads((Path(self.tmp.name) / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["proxy_urls"], [p1, p2])
        self.assertEqual(saved["telegram_token"], "x")
        self.press("12/с")
        self.assertEqual(self.bot.cfg["requests_per_second"], 12)
        self.press("🗑 1.")
        self.assertEqual(self.bot.cfg["proxy_urls"], [p2])
        self.press("Удалить все")
        self.assertEqual(kb.proxy_list(self.bot.cfg), [])

    def test_screenshot_goes_to_card(self):
        self.bot.tg.download = lambda file_id: b"img"
        orig = kb.ocr_image
        kb.ocr_image = lambda data, cmd="": OCR_RAW["screen_arne.png"]
        try:
            self.bot.handle_photo(self.CHAT, "file")
        finally:
            kb.ocr_image = orig
        card = self.tg.sent[-1]
        self.assertIn("Arne Schwarzmann", card)
        self.assertIn("05.03.2016", card)
        self.assertIn("TOP Zufriedenheit, Zuverlässig", card)
        self.press("Плашки")                              # плашки можно поправить кнопками
        self.assertIn("✅ TOP", str(self.tg.buttons))


class TestRobustness(unittest.TestCase):
    def test_charref_without_semicolon(self):
        html = (SAMPLES / "profile_43061549.html").read_text(encoding="utf-8")
        html = html.replace("Hengersberg", "&#8203Elbe\n    </div>", 1)
        self.assertNotIn("&#8203", kb.normalize_html(html))
        p = kb.parse_profile_html(html, 43061549)
        self.assertEqual((p.name, len(p.listings)), ("Alex", 2))
        self.assertEqual(kb.normalize_html("&#60;b&#62; &#228; &#x200bX"), "&lt;b&gt; ä X")

    def test_parse_error_is_one_id_error_not_crash(self):
        class Resp:
            status_code, text = 200, "<html>Aktiv seit 01.01.2020</html>"

        class Sess:
            def get(self, *a, **k):
                return Resp()

        f = kb.Fetcher(dict(CFG, max_retries=0))
        f._local.sessions, f._local.gen = {"": Sess()}, 0
        orig = kb.parse_profile_html
        kb.parse_profile_html = lambda *a: int("8203Elbe")
        try:
            res = f.get(1)
        finally:
            kb.parse_profile_html = orig
        self.assertEqual(res.status, "error")
        self.assertIn("parse", res.error)

    def test_proxy_formats(self):
        self.assertEqual(kb.normalize_proxy("socks5://u:p@1.2.3.4:5000"), "socks5://u:p@1.2.3.4:5000")
        self.assertEqual(kb.normalize_proxy("u:p@1.2.3.4:5000"), "socks5://u:p@1.2.3.4:5000")
        self.assertEqual(kb.normalize_proxy("1.2.3.4:5000:u:p"), "socks5://u:p@1.2.3.4:5000")
        self.assertEqual(kb.normalize_proxy("http://1.2.3.4:8080"), "http://1.2.3.4:8080")
        self.assertIsNone(kb.normalize_proxy("привет"))
        self.assertEqual(kb.mask_proxy("socks5://u:p@1.2.3.4:5000"), "socks5://u:***@1.2.3.4:5000")


class TestSpeed(unittest.TestCase):
    class Resp:
        status_code, text = 404, ""

    def fetcher_with_stub(self, cfg, code_for=lambda url: 404):
        f = kb.Fetcher(cfg)
        seen = []
        outer = self

        class Sess:
            def __init__(self, url):
                self.url = url

            def get(self, *a, **k):
                seen.append(self.url)
                r = outer.Resp()
                r.status_code = code_for(self.url)
                return r

        f._local.sessions, f._local.gen = {lane.url: Sess(lane.url) for lane in f.lanes}, 0
        return f, seen

    def test_two_proxies_double_the_speed(self):
        cfg = dict(CFG, requests_per_second=10, proxy_urls=["socks5://a:1@1.1.1.1:1", "socks5://b:2@2.2.2.2:2"])
        f, seen = self.fetcher_with_stub(cfg)
        t0 = time.time()
        for i in range(40):
            f.get(i)
        took = time.time() - t0
        self.assertLess(took, 2.6, "2 прокси × 10/с = 40 запросов примерно за 2 с")
        self.assertGreater(took, 1.5)
        self.assertEqual(sorted(set(seen)), sorted(cfg["proxy_urls"]))
        self.assertLess(abs(seen.count(cfg["proxy_urls"][0]) - 20), 3, "нагрузка делится поровну")

    def test_block_pauses_only_that_proxy(self):
        bad = "socks5://bad:1@1.1.1.1:1"
        cfg = dict(CFG, requests_per_second=50, block_threshold=3, max_retries=1,
                   proxy_urls=[bad, "socks5://good:2@2.2.2.2:2"])
        f, seen = self.fetcher_with_stub(cfg, code_for=lambda url: 403 if url == bad else 404)
        orig = kb.time.sleep
        kb.time.sleep = lambda s: None          # без реальных пауз между повторами
        try:
            results = [f.get(i) for i in range(20)]
        finally:
            kb.time.sleep = orig
        bad_lane = next(lane for lane in f.lanes if lane.url == bad)
        self.assertGreater(bad_lane.pause_until, time.monotonic(), "плохой прокси на паузе")
        self.assertEqual(f.paused_for(), 0, "но поиск не стоит — второй прокси работает")
        self.assertTrue(all(r.status == "missing" for r in results[-5:]), "после паузы всё идёт через хороший")

    def test_auto_workers(self):
        f = kb.Fetcher(dict(CFG, requests_per_second=10, workers=0, proxy_urls=["socks5://a:1@1.1.1.1:1"]))
        f.lanes[0].latency = 1.2
        self.assertEqual(f.worker_count(), 24)              # 10/с × 1.2 с × 2
        f.set_proxies(["socks5://a:1@1.1.1.1:1", "socks5://b:1@2.2.2.2:1", "socks5://c:1@3.3.3.3:1"])
        self.assertEqual(f.worker_count(), 60)              # 30/с × 1 с × 2
        self.assertNotEqual(kb.Fetcher(dict(CFG, workers=7)).worker_count(), 7, "ручные потоки больше не нужны")

    def test_found_date_goes_only_to_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_text = '{"telegram_token": "x", "seed_anchors": [[46211501, "24.03.2017"]]}'
            cfg_path.write_text(cfg_text, encoding="utf-8")
            bot = kb.Bot(dict(CFG, data_dir=tmp, allowed_chat_ids=["1"], telegram_token="x"), cfg_path)
            bot.tg = FakeTG()
            bot.anchors = kb.AnchorStore(Path(tmp) / "known_accounts.txt")
            run = kb.SearchRun(1, kb.Target("Arne", date(2016, 3, 5)))
            bot._on_match(run, kb.Match("exact", 41000123, "Arne"))
            self.assertIn("41000123;05.03.2016", (Path(tmp) / "known_accounts.txt").read_text(encoding="utf-8"))
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), cfg_text, "config.json не трогаем")
            self.assertIn("Это он — остановить поиск #1", str(bot.tg.buttons))
            bot.pool.shutdown()

    def test_old_config_keys_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.json"
            p.write_text('{"telegram_token": "x", "stop_on_exact_match": true, "found_accounts": [1], '
                         '"day_cache_days": 30}', encoding="utf-8")
            cfg = kb.load_config(p)
            self.assertNotIn("found_accounts", cfg)


class TestNotes(UIBase):
    """Заметка «чей аккаунт»: карточка → поиск → «Это он» → мониторинг → новое объявление."""

    def test_note_goes_from_card_to_monitoring(self):
        d = date(2016, 10, 1)
        ids = self.site.ids_on(d)
        self.site.special[ids[50]] = kb.Profile(ids[50], "Willi", d, {})
        self.text("Willi 01.10.2016")
        self.press("📝 Заметка")
        self.text("Петя, Audi A4")
        card = self.tg.sent[-1]
        self.assertIn("📝 Заметка: Петя, Audi A4", card)
        self.press("Искать")
        for _ in range(500):
            if any("НАЙДЕН" in t for t in self.tg.sent):
                break
            time.sleep(0.01)
        note_msg = next(t for t in self.tg.sent if "НАЙДЕН" in t)
        self.assertIn("📝 Петя, Audi A4", note_msg)
        self.wait_all()
        report = next(t for t in self.tg.sent if "Поиск #1 завершён" in t)
        self.assertIn("📝 Петя, Audi A4", report)
        key = str(ids[50])
        self.assertEqual(self.bot.state["watch"][key]["note"], "Петя, Audi A4")   # заметка ушла в мониторинг

        # проверки мониторинга: заметка в каждом сообщении
        pages = []
        self.bot.fetcher = type("F", (), {"get": lambda _s, uid, stop=None: pages.pop(0)})()

        def page(ad_ids):
            return kb.FetchResult("ok", profile=kb.Profile(int(key), "Willi", listings={
                a: {"title": f"Ad {a}", "url": f"u/{a}", "price": "5 €"} for a in ad_ids}))

        self.bot.state["watch"][key]["seen"] = None
        pages += [page(["1"]), page(["1", "2"])]
        first = self.bot.check_watch(key)
        new = self.bot.check_watch(key)
        self.assertIn("📝 Петя, Audi A4", first[0])
        self.assertTrue(new[0].startswith("🆕"))
        self.assertIn(">Willi</a>", kb.to_html(new[0]))
        self.assertNotIn("\nhttps://", kb.to_html(new[0]), "голых ссылок нет")
        self.assertIn("📝 Петя, Audi A4", new[0])

        # «о каждой проверке» — сообщение даже без новых, тоже с заметкой
        self.text(kb.M_MONITOR)
        self.assertIn("Willi — Петя, Audi A4", self.tg.sent[-1])
        self.press("🔔")
        self.assertTrue(self.bot.cfg["monitor_every_check"])
        pages.append(page(["1", "2"]))
        quiet = self.bot.check_watch(key)
        self.assertIn("новых нет", quiet[0])
        self.assertIn(f"s-bestandsliste.html?userId={key}", quiet[0])      # ссылка на аккаунт
        self.assertIn("📝 Петя, Audi A4", quiet[0])

        # изменить заметку: список → карточка аккаунта → 📝
        self.text(kb.M_MONITOR)
        self.press("1. Петя")
        self.press("📝 Заметка")
        self.text("Вася — перекупщик")
        self.assertEqual(self.bot.state["watch"][key]["note"], "Вася — перекупщик")
        self.assertIn("✅ Сохранено", self.tg.sent[-1])        # вернулись в карточку
        self.press("📝 Заметка")
        self.text("-")
        self.assertEqual(self.bot.state["watch"][key]["note"], "")

    def test_add_to_monitoring_with_note(self):
        self.text(kb.M_MONITOR)
        self.press("Добавить")
        self.text("https://www.kleinanzeigen.de/s-bestandsliste.html?userId=40300011 Петя, BMW")
        self.assertEqual(self.bot.state["watch"]["40300011"]["note"], "Петя, BMW")
        self.text("/watch 40300012 Аня")
        self.assertEqual(self.bot.state["watch"]["40300012"]["note"], "Аня")
        self.assertEqual(kb.parse_watch_input("12345678"), (12345678, ""))
        self.assertEqual(kb.parse_watch_input("привет"), (None, ""))

    def test_note_in_text_input(self):
        t = kb.parse_target_text("Имя: Willi\nДата регистрации: 01.10.2016\nЗаметка: Петя")
        self.assertEqual(t.note, "Петя")
        self.assertEqual(kb.Target.from_dict(t.to_dict()).note, "Петя")


class TestAnchorBase(unittest.TestCase):
    def test_one_record_per_date_and_compaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "known_accounts.txt"
            # старый «раздутый» файл: много записей на одни и те же даты
            path.write_text("".join(f"{40000000 + i};0{1 + i % 3}.10.2016\n" for i in range(300)), encoding="utf-8")
            store = kb.AnchorStore(path)
            self.assertEqual(len(store), 3, "по одной записи на дату")
            self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), 3, "файл сжат")
            self.assertFalse(store.add(40999999, date(2016, 10, 1)), "дата уже есть — не добавляем")
            self.assertTrue(store.add(41000000, date(2016, 10, 9)))
            self.assertEqual(len(kb.AnchorStore(path)), 4)

    def test_repo_base_is_not_duplicated_in_data_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "known_accounts"
            base.write_text("46211501;24.03.2017\n", encoding="utf-8")
            own = Path(tmp) / "known_accounts.txt"
            own.write_text("46211999;24.03.2017\n46300000;25.03.2017\n", encoding="utf-8")
            store = kb.AnchorStore(own, extra_files=[base])
            self.assertEqual(store.items(), [(46211501, date(2017, 3, 24)), (46300000, date(2017, 3, 25))])


class TestNoteDuringSearch(UIBase):
    def test_note_added_while_searching(self):
        d = date(2016, 10, 1)
        ids = self.site.ids_on(d)
        self.site.special[ids[50]] = kb.Profile(ids[50], "Willi", d, {})
        self.site.special[ids[900]] = kb.Profile(ids[900], "Willi", d, {})
        hold = threading.Event()
        self.addCleanup(hold.set)
        orig_get = self.site.get

        def slow(uid, stop=None):
            # после первого совпадения перебор «зависает», пока тест не добавит заметку
            if threading.current_thread().name.startswith("fetch") and ids[50] + 300 < uid <= ids[-1] + 100:
                while not hold.is_set():
                    if stop is not None and stop.is_set():
                        return kb.FetchResult("error", error="stopped")
                    time.sleep(0.005)
            return orig_get(uid, stop)

        self.site.get = slow
        self.start_search("Willi 01.10.2016")              # забыли заметку
        self.bot.cfg["parallel_searches"] = 1              # второй поиск — в корзину
        self.start_search("Privat 05.10.2016")
        for _ in range(500):
            if any("НАЙДЕН" in t for t in self.tg.sent):
                break
            time.sleep(0.01)
        first = next(t for t in self.tg.sent if "НАЙДЕН" in t)
        self.assertNotIn("📝", first)

        self.text(kb.M_TASKS)
        self.assertIn("📝 #1", str(self.tg.buttons))
        self.assertIn("📝 #2", str(self.tg.buttons))        # и у ждущего в корзине
        self.press("📝 #1")
        self.text("Петя, Audi A4")
        self.assertEqual(self.bot.runs[1].target.note, "Петя, Audi A4")
        self.assertIn("📝 Петя, Audi A4", self.tg.sent[-1])  # видно в «Задачах»
        self.assertEqual(self.bot.notes_by_uid[ids[50]], "Петя, Audi A4")  # и у уже найденного
        self.press("📝 #2")
        self.text("Аня")
        self.assertEqual(self.bot.runs[2].target.note, "Аня")

        hold.set()
        self.wait_all()
        second = [t for t in self.tg.sent if "НАЙДЕН" in t and "поиск #1" in t][-1]
        self.assertIn("📝 Петя, Audi A4", second)           # следующие уведомления — с заметкой
        report = next(t for t in self.tg.sent if "Поиск #1 завершён" in t)
        self.assertIn("📝 Петя, Audi A4", report)
        self.assertTrue(any("Поиск #2" in t and "📝 Аня" in t for t in self.tg.sent))

    def test_remove_note_and_finished_search(self):
        self.site.gate = threading.Event()
        self.text("Willi 01.10.2016")
        self.press("📝 Заметка")
        self.text("Петя")
        self.press("Искать")
        self.text(kb.M_TASKS)
        self.press("📝 #1")
        self.text("-")
        self.assertEqual(self.bot.runs[1].target.note, "")
        self.text(kb.M_TASKS)
        self.press("📝 #1")
        self.text(kb.M_STATUS)                            # кнопка меню отменяет ввод заметки
        self.assertIsNone(self.bot.ui(self.CHAT)["step"])
        self.assertFalse(self.bot.set_run_note(99, "x"))


class TestMonitorAds(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bot = kb.Bot(dict(CFG, data_dir=self.tmp.name, allowed_chat_ids=["1"], telegram_token="x"))
        self.bot.tg = self.tg = FakeTG()
        self.pages = []
        self.bot.fetcher = type("F", (), {"get": lambda _s, uid, stop=None: self.pages.pop(0)})()
        self.bot.state["watch"]["5"] = {"name": "Willi", "note": "Петя", "seen": None, "next": 0, "fails": 0}

    def tearDown(self):
        self.bot.pool.shutdown()
        self.tmp.cleanup()

    def page(self, ads):
        return kb.FetchResult("ok", profile=kb.Profile(5, "Willi", listings={
            a: {"title": t, "url": f"https://www.kleinanzeigen.de/s-anzeige/x/{a}", "price": "50 €"}
            for a, t in ads.items()}))

    def check(self, ads):
        self.pages.append(self.page(ads))
        return self.bot.check_watch("5")

    def test_dyson_deleted_nintendo_posted(self):
        self.check({})                                         # было 0 объявлений
        new1 = self.check({"1001": "Dyson V11"})               # стало 1 — Dyson
        self.assertIn("🆕", new1[0])
        self.assertIn("Dyson", new1[0])
        new2 = self.check({"1002": "Nintendo Switch"})         # Dyson удалил, залил Nintendo — снова 1
        self.assertEqual(len(new2), 1, "количество то же, но объявление новое — должно прийти")
        self.assertIn("Nintendo", new2[0])

    def test_same_ad_id_new_title(self):
        self.check({"1001": "Dyson V11"})
        msg = self.check({"1001": "Nintendo Switch"})          # отредактировал: тот же ID, другое название
        self.assertEqual(len(msg), 1)
        self.assertIn("было: ", msg[0])
        self.assertIn("было: Dyson V11", msg[0])
        self.assertEqual(self.check({"1001": "Nintendo  switch"}), [], "регистр/пробелы — не замена")

    def test_list_of_all_new_ads_by_button(self):
        self.check({"1": "Altes"})                             # было на момент добавления — не «новое»
        self.check({"1": "Altes", "2": "Dyson V11"})
        self.check({"1": "Altes", "3": "Nintendo Switch"})
        self.assertEqual([a["title"] for a in self.bot.state["watch"]["5"]["new_ads"]], ["Dyson V11", "Nintendo Switch"])
        self.bot.screen_monitor("1")
        self.assertIn("🆕2", self.tg.sent[-1])                 # в списке видно число новых
        self.bot.handle_callback("1", "w:card:5", 7)           # карточка аккаунта
        self.assertIn("📜 Новые (2)", str(self.tg.buttons))
        self.bot.handle_callback("1", "w:ads:5", 7)
        text = self.tg.sent[-1]
        self.assertIn("новых 2", text)
        self.assertIn("📝 Петя", text)
        self.assertLess(text.index("Nintendo"), text.index("Dyson"), "новые сверху")
        self.assertIn("Dyson V11", text)
        self.assertNotIn("Altes", text)
        self.assertIn("Nintendo Switch", text)
        self.assertNotIn("Altes", text)
        self.bot.handle_callback("1", "w:ads:*", 7)            # список по всем аккаунтам
        self.assertIn("Nintendo Switch", self.tg.sent[-1])

    def test_active_accounts_button(self):
        self.bot.state["watch"]["6"] = {"name": "Quiet", "note": "", "seen": ["9"], "next": 9e12, "fails": 0}
        self.bot.handle_callback("1", "w:active", 7)
        self.assertIn("Активных нет", self.tg.sent[-1])
        self.check({"1": "Altes"})                             # первая проверка — не активность
        self.bot.handle_callback("1", "w:active", 7)
        self.assertIn("Активных нет", self.tg.sent[-1])
        self.check({"1": "Altes", "2": "Dyson V11"})           # залил новое
        self.check({"1": "Altes", "2": "Nintendo Switch"})     # заменил
        self.bot.screen_monitor("1")
        self.assertIn("🔥 Активные (1)", str(self.tg.buttons))
        self.bot.handle_callback("1", "w:active", 7)
        text = self.tg.sent[-1]
        self.assertIn("1/2", text)
        self.assertIn("Willi", text)
        self.assertIn("📝 Петя", text)
        self.assertIn("🆕1 ✏️1", text)
        self.assertIn("Willi", text)
        self.assertNotIn("Quiet", text)
        self.assertIn("w:card:5", str(self.tg.buttons))

    def test_added_date_in_card_and_list(self):
        self.bot.add_watch(9, "Neu", note="Вася")
        self.bot.state["watch"]["9"]["added"] = time.mktime((2026, 11, 13, 14, 5, 0, 0, 0, -1))
        self.bot.handle_callback("1", "w:card:9", 7)
        self.assertIn("в мониторинге с 13.11.2026 14:05", self.tg.edits[-1])
        self.bot.handle_callback("1", "w:card:5", 7)           # добавлен до обновления — даты нет
        self.assertIn("дата неизвестна", self.tg.edits[-1])
        self.bot.screen_monitor("1")
        self.assertIn("Neu — Вася", self.tg.sent[-1])

    def test_export_all_ads_file(self):
        self.bot.state["watch"]["6"] = {"name": "Quiet", "note": "", "seen": ["9"], "next": 9e12, "fails": 0}
        self.check({"1": "Altes"})                             # было ещё до мониторинга — тоже в таблице
        self.check({"1": "Altes", "2": "Dyson V11"})
        self.check({"1": "Altes", "3": "Nintendo <Switch>"})  # Dyson снят
        views = {"1": 50, "3": 7}
        self.bot.fetcher.get_views = lambda ad_id, stop=None: views.get(ad_id)
        self.bot.screen_monitor("1")
        self.assertIn("📥 Файлом (3)", str(self.tg.buttons))
        self.assertIn("🔗 Таблица", str(self.tg.buttons))
        self.bot._send_report(["1"], auto=False)
        name, html, caption = self.tg.files[-1]
        self.assertTrue(name.endswith(".html"))
        self.assertIn("объявлений за всё время: 3", caption)
        self.assertIn("🔥 1 · 💤 1", caption)
        self.assertIn('href="https://www.kleinanzeigen.de/s-anzeige/x/2"', html)
        self.assertIn("Nintendo &lt;Switch&gt;", html)            # экранировано
        self.assertIn(">Altes<", html)
        self.assertIn("снято", html)
        self.assertLess(html.index("Nintendo"), html.index("Dyson"))
        self.assertLess(html.index("Dyson"), html.index(">Altes<"), "новые сверху (по ID в пределах дня)")
        self.assertIn("<td class=r>50</td>", html)
        self.assertIn("Петя", html)
        self.assertNotIn("location.reload", html, "файл сам не перезагружается — только живая ссылка")

    def test_post_date_from_profile_list(self):
        now = time.mktime((2026, 11, 14, 18, 0, 0, 0, 0, -1))
        self.assertEqual(kb.posted_ts("Heute, 14:05", now),
                         (time.mktime((2026, 11, 14, 14, 5, 0, 0, 0, -1)), True))
        self.assertEqual(kb.posted_ts("Gestern, 09:12", now),
                         (time.mktime((2026, 11, 13, 9, 12, 0, 0, 0, -1)), True))
        self.assertEqual(kb.posted_ts("10.11.2026", now), (time.mktime((2026, 11, 10, 0, 0, 0, 0, 0, -1)), False))
        self.assertEqual(kb.posted_ts("", now), (None, False))
        raw = (SAMPLES / "profile_26402834.html").read_text(encoding="utf-8")
        ads = kb.parse_profile_html(raw, 26402834).listings
        self.assertTrue(ads and all(kb.posted_ts(a["posted"])[0] for a in ads.values()), "дата у каждого")
        w = {}
        self.bot._remember_ads(w, {"7": {"title": "A", "posted": "Heute, 14:05"}}, now)
        self.bot._remember_ads(w, {"7": {"title": "A", "posted": "14.11.2026"}}, now + 86400)
        self.assertTrue(w["ads"]["7"]["posted_time"], "точное время не затирается датой")

    def test_old_state_gets_ads_registry(self):
        st = {"watch": {"5": {"name": "W", "seen": ["1", "2"], "titles": {"2": "Lampe"},
                              "new_ads": [{"id": "2", "title": "Lampe", "url": "u2", "at": 100}]}}}
        (Path(self.tmp.name) / "state.json").write_text(json.dumps(st), encoding="utf-8")
        reg = self.bot._load_state()["watch"]["5"]["ads"]
        self.assertEqual(reg["2"]["title"], "Lampe")
        self.assertEqual(reg["2"]["first"], 100)

    def test_delta_window_button(self):
        self.assertEqual(self.bot.cfg["delta_hours"], 3)
        self.bot.handle_callback("1", "w:rep", 7)
        self.assertEqual(self.bot.cfg["delta_hours"], 6)
        self.assertIn("📊 Δ 6 ч", str(self.tg.buttons))

    def test_hourly_stats_are_silent(self):
        self.check({"1": "Altes"})
        self.bot.fetcher.get_views = lambda ad_id, stop=None: 50
        self.assertTrue(self.bot.stats_due(), "первый сбор — сразу")
        n_msgs = len(self.tg.sent)
        self.bot.collect_stats()
        self.assertEqual(self.bot.state["watch"]["5"]["ads"]["1"]["views"], 50)
        self.assertEqual(self.bot.state["watch"]["5"]["ads"]["1"]["vh"][-1][1], 50, "замер записан в историю")
        self.assertFalse(self.bot.stats_due(), "следующий — через час")
        self.assertEqual(len(self.tg.sent), n_msgs, "молча: ничего не присылает")
        self.assertIsNone(self.tg.files, "и файлов не присылает")

    def test_delta_over_window_and_removed_ad_keeps_last(self):
        h = 3600
        r = {"vh": [[0, 50], [h, 60], [2 * h, 70], [3 * h, 80], [4 * h, 95]]}
        self.assertEqual(self.bot._views_delta(r, 3 * h), 35, "95 сейчас − 60 три часа назад")
        self.assertEqual(self.bot._views_delta(r, 1 * h), 15)
        self.assertEqual(self.bot._views_delta({"vh": [[0, 10], [h, 25]]}, 3 * h), 15, "истории меньше окна")
        self.assertEqual(self.bot._views_delta({"vh": [[4 * h, 40]], "posted": 3.5 * h, "posted_time": True},
                                               3 * h), 40, "выложено внутри окна — все просмотры новые")
        self.assertIsNone(self.bot._views_delta({}, 3 * h))
        # снятое объявление: последние просмотры и последний прирост остаются
        self.check({"1": "Altes", "2": "Lampe"})
        ad = self.bot.state["watch"]["5"]["ads"]["1"]
        ad["vh"] = [[time.time() - 4 * h, 50], [time.time() - h, 80]]
        ad["views"] = 80
        self.check({"2": "Lampe"})                             # «Altes» сняли
        self.bot.fetcher.get_views = lambda ad_id, stop=None: 5 if ad_id == "2" else None
        self.bot.collect_stats()                               # снятые не опрашиваются
        html, _ = self.bot.export_ads_html()
        altes = html[html.rindex("<tr", 0, html.index(">Altes<")):html.index(">Altes<")]
        self.assertIn('data-v="80" data-d="30"', altes, "последние просмотры и последний прирост")
        self.assertIn("class=gone", altes)
        for k in ("t", "p", "v", "d"):
            self.assertIn(f'data-k="{k}"', html, "заголовки сортируются нажатием")
        self.assertIn("font:17px", html)
        self.assertIn("width:auto", html)

    def test_live_page_by_permanent_link(self):
        import urllib.request
        self.bot.cfg["web_port"] = 0
        self.assertIn("выключено", self.bot.start_web())
        self.bot.cfg.update(web_port=18000 + random.randint(0, 999), web_lan=False)
        self.assertIsNone(self.bot.start_web())
        try:
            self.check({"1": "Altes"})
            self.bot.handle_callback("1", "w:link", 7)
            text = self.tg.sent[-1]
            url = re.search(r"http://127\.0\.0\.1:\d+/r/\S+", text).group(0)
            page = urllib.request.urlopen(url, timeout=5).read().decode("utf-8")
            self.assertIn(">Altes<", page)
            self.assertIn("location.reload", page, "живая страница обновляется сама")
            self.check({"1": "Altes", "2": "Lampe"})           # новое объявление — сразу видно по той же ссылке
            self.assertIn(">Lampe<", urllib.request.urlopen(url, timeout=5).read().decode("utf-8"))
            with self.assertRaises(Exception):                 # без ключа — ничего не показывает
                urllib.request.urlopen(url.rsplit("/", 1)[0] + "/wrongkey", timeout=5)
        finally:
            self.bot.web.shutdown()
            self.bot.web.server_close()

    def test_price_value(self):
        self.assertEqual(kb.price_value("1.250 € VB"), 1250)
        self.assertEqual(kb.price_value("10,50 €"), 10.5)
        self.assertEqual(kb.price_value("Zu verschenken"), 0)
        self.assertIsNone(kb.price_value(""))
        self.assertIsNone(kb.price_value("VB"))

    def test_old_state_without_titles_does_not_spam(self):
        w = self.bot.state["watch"]["5"]
        w["seen"] = ["1001"]                                   # формат прошлой версии: только ID
        self.assertEqual(self.check({"1001": "Dyson V11"}), [])
        self.assertIn("✏️", self.check({"1001": "Nintendo Switch"})[0])


class TestAntiHolder(UIBase):
    def test_mark_on_card_goes_to_monitoring_and_protects(self):
        d = date(2016, 10, 1)
        ids = self.site.ids_on(d)
        self.site.special[ids[50]] = kb.Profile(ids[50], "Willi", d, {})   # единственный точный — сам в мониторинг
        self.site.error_rate = 0                               # нужный профиль должен открыться наверняка
        self.text("Willi 01.10.2016")                          # карточка «Понял так»
        self.assertIn("🛡 AntiHolder: нет", self.tg.sent[-1])
        self.press("Это AntiHolder?")
        self.assertIn("🛡 AntiHolder: да", self.tg.edits[-1])
        self.assertIn("✅ Это AntiHolder", str(self.tg.buttons))
        self.press("Искать")
        self.wait_all()
        key = next(k for k, w in self.bot.state["watch"].items() if w.get("anti"))
        self.assertTrue(self.bot.state["watch"][key]["anti"], "пометка перешла в мониторинг")
        self.bot.state["watch"]["777"] = {"name": "Plain", "note": "", "seen": [], "next": 9e12, "fails": 0}
        # список, карточка, таблица — везде видно
        self.text(kb.M_MONITOR)
        self.assertIn("🛡 Willi", self.tg.sent[-1])
        self.bot.handle_callback(self.CHAT, f"w:card:{key}", 7)
        self.assertIn("🛡 AntiHolder — защищён", self.tg.edits[-1])
        self.assertIn("🛡 AntiHolder", self.bot.export_ads_html()[0])
        # «Очистить» убирает всех, кроме AntiHolder
        self.bot.handle_callback(self.CHAT, "w:clearask", 7)
        self.assertIn("AntiHolder (1) останутся", self.tg.edits[-1])
        self.press("Да, убрать")
        self.assertEqual(list(self.bot.state["watch"]), [key])
        # старая кнопка удаления и /unwatch не трогают AntiHolder
        self.bot.handle_callback(self.CHAT, f"w:del:{key}", 7)
        self.text(f"/unwatch {key}")
        self.assertIn(key, self.bot.state["watch"])
        # удаление через карточку — только после двух подтверждений
        self.bot.handle_callback(self.CHAT, f"w:delask:{key}", 7)
        self.assertIn("защищён от удаления", self.tg.edits[-1])
        self.press("Удалить AntiHolder")
        self.assertIn("второе подтверждение", self.tg.edits[-1])
        self.assertIn(key, self.bot.state["watch"], "после первого — ещё на месте")
        self.press("Да, удалить навсегда")
        self.assertNotIn(key, self.bot.state["watch"])

    def test_mark_and_unmark_from_card(self):
        self.bot.state["watch"]["5"] = {"name": "Willi", "note": "Петя", "seen": [], "next": 9e12, "fails": 0}
        self.bot.handle_callback(self.CHAT, "w:card:5", 7)
        self.press("🛡 AntiHolder")
        self.assertTrue(self.bot.state["watch"]["5"]["anti"])
        self.assertIn("📝 Петя", self.tg.edits[-1])
        self.press("Снять AntiHolder")
        self.assertTrue(self.bot.state["watch"]["5"]["anti"], "снятие — только после подтверждения")
        self.press("Да, снять")
        self.assertFalse(self.bot.state["watch"]["5"]["anti"])
        self.bot.handle_callback(self.CHAT, "w:delask:5", 7)
        self.press("Да, убрать")                               # обычный аккаунт — одно подтверждение
        self.assertNotIn("5", self.bot.state["watch"])


class TestQueueSurvivesRestart(UIBase):
    def test_queue_and_progress_saved_and_restored(self):
        self.site.gate = threading.Event()                 # запросы «висят» — поиски не заканчиваются
        self.bot.cfg["parallel_searches"] = 1
        self.start_search("Willi 01.10.2016")              # #1 в работе
        self.start_search("Anna 02.10.2016")               # #2 в корзине
        run2 = self.bot.runs[2]                            # прогресс поиска (как будто частично пройден)
        run2.job.first, run2.job.last, run2.job.cursor, run2.job.checked = 1000, 1999, 1500, 500
        self.bot._persist_runs()
        state = json.loads((Path(self.tmp.name) / "state.json").read_text(encoding="utf-8"))
        self.assertEqual([d["num"] for d in state["searches"]], [1, 2])
        # «свет выключили»: новый бот с той же папкой данных
        bot2 = kb.Bot(dict(self.bot.cfg), Path(self.tmp.name) / "config.json")
        try:
            self.assertEqual(sorted(bot2.runs), [1, 2], "корзина и идущий поиск не пропали")
            r2 = bot2.runs[2]
            self.assertEqual((r2.job.first, r2.job.last, r2.job.cursor, r2.job.checked), (1000, 1999, 1500, 500),
                             "прогресс сохранён — продолжит с того же места")
            self.assertEqual(r2.target.name, "Anna")
            self.assertEqual(bot2.runs[1].target.name, "Willi")
            self.assertEqual(bot2.next_num, 3, "номера продолжаются")
            self.assertEqual(len(bot2.restored), 2)
            self.assertTrue(bot2.find_duplicates("Willi", date(2016, 10, 1))[0].startswith("🔄"), "дубль — идущий поиск")
        finally:
            bot2.pool.shutdown(wait=False)
        self.site.gate.set()
        self.wait_all()
        state = json.loads((Path(self.tmp.name) / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["searches"], [], "корзина опустела — на диске тоже пусто")

    def test_resumed_search_does_not_locate_again(self):
        d = date(2016, 10, 1)
        ids = self.site.ids_on(d)
        self.site.error_rate = 0
        run = kb.SearchRun(5, kb.Target("Willi", d))
        run.job.first, run.job.last = ids[0], ids[-1]
        run.job.cursor = ids[len(ids) // 2]
        run.job.checked = start_checked = 777
        self.bot.runs[5] = run
        self.bot._start_queued()
        self.wait_all()
        everything = "\n".join(self.tg.sent)
        self.assertNotIn("📍 Поиск #5", everything, "диапазон не ищется заново")
        self.assertIn("Поиск #5 завершён", everything)
        self.assertEqual(run.job.checked + len(run.job.error_ids),
                         start_checked + (ids[-1] - ids[len(ids) // 2] + 1), "досчитал только остаток")


class TestPriority(UIBase):
    def test_priority_replaces_one_running_and_keeps_its_progress(self):
        self.site.gate = threading.Event()
        self.bot.cfg["parallel_searches"] = 1
        self.start_search("Willi 01.10.2016")              # #1 идёт
        self.start_search("Anna 02.10.2016")               # #2 ждёт в корзине
        self.text("Privat 05.10.2016")
        self.press("Искать первым")                        # #3 — приоритет
        self.assertIn("уступает место", self.tg.sent[-1])
        wait_for(lambda: 3 in self.bot.runs and self.bot.runs[3].thread is not None, "#3 пошёл в работу")
        wait_for(lambda: self.bot.runs[1].thread is None, "#1 ушёл в корзину")
        self.assertEqual([r.num for r in self.bot.queued_runs()], [1, 2], "#1 — первым в корзине, затем #2")
        self.assertEqual([r.num for r in self.bot.active_runs()], [3])
        self.text(kb.M_TASKS)
        self.assertIn("⚡ #2", str(self.tg.buttons), "из корзины тоже можно «⚡ первым»")
        self.site.gate.set()
        self.wait_all()
        everything = "\n".join(self.tg.sent)
        for n in (1, 2, 3):
            self.assertIn(f"Поиск #{n} завершён", everything)


class TestProxyFailover(unittest.TestCase):
    def test_dead_proxy_is_paused_reported_and_kept(self):
        notes = []
        good, bad = "socks5://u:p@1.1.1.1:1", "socks5://u:p@2.2.2.2:2"
        f = kb.Fetcher(dict(CFG, proxy_urls=[bad, good], requests_per_second=1000, max_retries=3,
                            proxy_fail_threshold=3), notify=notes.append)
        state = {"bad_alive": False}

        class Sess:
            def __init__(self, url):
                self.url = url

            def get(self, url, timeout=None, headers=None):
                if self.url == bad and not state["bad_alive"]:
                    raise kb.requests.exceptions.ConnectTimeout("dead")
                return type("R", (), {"status_code": 404, "text": ""})()
        f._session = lambda lane: Sess(lane.url)
        for uid in range(40):
            self.assertEqual(f.get(uid).status, "missing", "каждый запрос всё равно получил ответ")
        bad_lane = next(x for x in f.lanes if x.url == bad)
        self.assertTrue(bad_lane.dead)
        self.assertGreater(bad_lane.pause_until, time.monotonic(), "нерабочий прокси на паузе")
        self.assertEqual(sum("перестал работать" in n for n in notes), 1, "сообщение — один раз")
        self.assertIn("Из списка не удаляю", notes[0])
        self.assertEqual(len(f.lanes), 2, "прокси остался в списке")
        good_lane = next(x for x in f.lanes if x.url == good)
        before = bad_lane.requests
        for uid in range(40, 60):
            f.get(uid)
        self.assertEqual(bad_lane.requests, before, "пока на паузе — запросы идут через другой")
        self.assertGreater(good_lane.requests, 20)
        state["bad_alive"] = True                          # ожил — после паузы снова в работе
        bad_lane.pause_until = 0
        for uid in range(60, 80):
            f.get(uid)
        self.assertFalse(bad_lane.dead)
        self.assertTrue(any("снова работает" in n for n in notes))

    def test_telegram_flood_wait_does_not_freeze_buttons(self):
        api = kb.TelegramAPI("123:abc")
        api.http = type("H", (), {"post": lambda *a, **k: type("R", (), {
            "json": lambda self: {"ok": False, "error_code": 429, "parameters": {"retry_after": 900}}})()})()
        t0 = time.time()
        self.assertIsNone(api.call("sendMessage", chat_id="1", text="x"))
        self.assertLess(time.time() - t0, 2, "кнопка не ждёт 15 минут")

    def test_notifications_go_through_queue(self):
        tmp = tempfile.TemporaryDirectory()
        bot = kb.Bot(dict(CFG, data_dir=tmp.name, allowed_chat_ids=["1"], telegram_token="x"))
        slow = threading.Event()

        class SlowTG(FakeTG):
            def send(self, *a, **k):
                slow.wait(5)
                return super().send(*a, **k)
        bot.tg = SlowTG()
        bot.outbox = kb.queue.Queue()
        threading.Thread(target=bot._outbox_loop, name="tg-outbox", daemon=True).start()
        t0 = time.time()
        for i in range(5):
            bot.broadcast(f"сообщение {i}")
        self.assertLess(time.time() - t0, 0.5, "поиск/мониторинг не ждут Telegram")
        slow.set()
        wait_for(lambda: len(bot.tg.sent) == 5, "очередь всё отправила")
        self.assertEqual(bot.tg.sent, [f"сообщение {i}" for i in range(5)], "порядок сохранён")
        bot.pool.shutdown()
        tmp.cleanup()


class TestDuplicates(UIBase):
    def test_same_account_twice(self):
        self.site.gate = threading.Event()
        self.bot.cfg["parallel_searches"] = 1
        self.start_search("Willi 01.10.2016")                  # #1 в работе
        self.start_search("Anna 02.10.2016")                   # #2 в корзине
        self.text("willi 01.10.2016 top")                      # дубль #1 (регистр/плашки не важны)
        self.assertIn("⚠️ Возможный дубль", self.tg.sent[-1])
        self.assertIn("поиск #1", self.tg.sent[-1])
        self.assertNotIn("🔍 Искать", str(self.tg.buttons), "вместо «Искать» — подтверждение")
        self.assertIn("🚀 Всё равно искать", str(self.tg.buttons))
        self.start_search("Anna 02.10.2016")                   # дубль того, что в корзине («Искать» не сработает)
        joined = "\n".join(self.tg.sent + self.tg.edits)
        self.assertIn("уже ждёт в корзине — поиск #2", joined)
        self.assertEqual(sorted(self.bot.runs), [1, 2], "дубли без подтверждения не добавились")
        self.start_search("Willi 03.10.2016")                  # то же имя, другая дата — не дубль
        self.assertEqual(sorted(self.bot.runs), [1, 2, 3])
        self.site.gate.set()
        self.wait_all()
        self.start_search("Willi 01.10.2016")                  # уже искали раньше — снова спрашивает
        self.assertNotIn(4, self.bot.runs)
        self.assertIn("уже искали", self.tg.edits[-1])        # «Искать» не запустил, а показал, где был
        self.press("Всё равно искать")                         # подтвердил — запускается
        self.assertIn(4, self.bot.runs)

    def test_ocr_typo_and_cancel(self):
        self.site.gate = threading.Event()
        self.start_search("Jürgen Müller 05.10.2016")
        self.text("Juergen Mueler 05.10.2016")                  # умлауты + опечатка распознавания
        self.assertIn("⚠️ Возможный дубль", self.tg.sent[-1])
        self.press("Отмена")
        self.assertEqual(sorted(self.bot.runs), [1])
        self.assertIn("Отменено", self.tg.edits[-1])

    def test_duplicate_of_monitored_account(self):
        self.bot.state["watch"]["777"] = {"name": "Klaus Becker", "note": "Петя", "seen": [], "next": 9e12,
                                          "fails": 0, "added": time.mktime((2026, 11, 13, 10, 0, 0, 0, 0, -1)),
                                          "aktiv_seit": "07.03.2015"}
        self.text("Klaus Becker 07.03.2015")
        card = self.tg.sent[-1]
        self.assertIn("уже в мониторинге с 13.11.2026", card)
        self.assertIn("userId=777", card)
        self.assertIn("📝 Петя", card)
        self.text("Klaus Becker 08.03.2015")                   # другая дата регистрации — другой человек
        self.assertNotIn("дубль", self.tg.sent[-1])
        del self.bot.state["watch"]["777"]["aktiv_seit"]       # старая запись без даты — спросит по нику
        self.text("Klaus Becker 08.03.2015")
        self.assertIn("дата регистрации у него не записана", self.tg.sent[-1])


class TestEveryMonitorButtonResponds(UIBase):
    """Каждая кнопка мониторинга и карточки аккаунта что-то отвечает и не роняет бота."""

    def test_every_button(self):
        self.bot.state["watch"]["5"] = {"name": "Willi", "note": "Петя", "seen": ["1"], "next": 9e12, "fails": 0,
                                        "added": time.time(), "anti": True,
                                        "ads": {"1": {"title": "Lampe", "url": "u/1", "price": "5 €", "first": 1}},
                                        "new_ads": [{"id": "1", "title": "Lampe", "url": "u/1", "at": 1}]}
        self.bot.state["watch"]["6"] = {"name": "Anna", "note": "", "seen": [], "next": 9e12, "fails": 0}
        self.bot.fetcher.get_views = lambda ad_id, stop=None: 7
        screens = [lambda: self.text(kb.M_MONITOR), lambda: self.bot.handle_callback(self.CHAT, "w:card:5", 7),
                   lambda: self.bot.handle_callback(self.CHAT, "w:card:6", 7)]
        for open_screen in screens:
            open_screen()
            for data in [b["callback_data"] for row in self.tg.buttons for b in row if b["callback_data"] != "noop"]:
                open_screen()
                before = len(self.tg.sent) + len(self.tg.edits)
                self.bot.handle_callback(self.CHAT, data, 7)        # не должно падать
                for _ in range(200):                               # «Файлом» отвечает сразу, файл — следом
                    if len(self.tg.sent) + len(self.tg.edits) > before:
                        break
                    time.sleep(0.01)
                self.assertGreater(len(self.tg.sent) + len(self.tg.edits), before, f"кнопка {data} молчит")
        for _ in range(300):
            if self.tg.files:
                break
            time.sleep(0.01)
        self.assertTrue(self.tg.files, "«📥 Файлом» прислал файл")
        self.assertIn("5", self.bot.state["watch"], "AntiHolder пережил все кнопки")



class TestMonitorScreen(unittest.TestCase):
    def test_many_accounts_paged_and_check_all_on_top(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = kb.Bot(dict(CFG, data_dir=tmp, allowed_chat_ids=["1"], telegram_token="x"))
            tg = bot.tg = FakeTG()
            for i in range(40):
                bot.state["watch"][str(40000000 + i)] = {"name": f"N{i}", "note": "", "seen": [], "next": 9e12,
                                                         "fails": 0}
            bot.screen_monitor("1")
            self.assertIn("Проверить всех", tg.buttons[0][-1]["text"], "кнопка — в первом ряду")
            self.assertLessEqual(sum(len(r) for r in tg.buttons), 100, "лимит Telegram — 100 кнопок")
            self.assertLess(len(tg.sent[-1]), 4000)
            self.assertIn("стр. 1/3", tg.sent[-1], "40 аккаунтов — 3 страницы по 15")
            bot.handle_callback("1", "w:pg:2", 7)
            self.assertIn("N39", tg.edits[-1])
            self.assertNotIn("N0 ", tg.edits[-1])
            bot.handle_callback("1", "w:all", 7)
            self.assertTrue(all(w.get("manual") for w in bot.state["watch"].values()), "проверяются все 40")
            bot.pool.shutdown()



class TestButtonLimit(unittest.TestCase):
    def test_fit_and_fallback_to_text(self):
        rows = [[kb.btn(str(i), "noop")] * 4 for i in range(41)]          # 164 кнопки, как было у тебя
        fitted = kb.TelegramAPI._fit(rows)
        self.assertLessEqual(sum(len(r) for r in fitted), 100)
        api = kb.TelegramAPI("123:abc")
        calls = []

        def fake_call(method, **params):
            calls.append("reply_markup" in params)
            return None if "reply_markup" in params else {"message_id": 1}   # Telegram отклонил кнопки
        api.call = fake_call
        self.assertEqual(api.send("1", "текст", rows), 1, "текст всё равно доставлен")
        self.assertEqual(calls, [True, True, False])

    def test_names_are_links_and_text_escaped(self):
        text = f"🆕 {kb.plink(5, 'Anna & <Co>')} — {kb.link('Lampe', 'https://x/s-anzeige/1?a=1&b=2')}"
        html = kb.to_html(text)
        self.assertEqual(html, '🆕 <a href="https://www.kleinanzeigen.de/s-bestandsliste.html?userId=5">'
                               'Anna &amp; &lt;Co&gt;</a> — <a href="https://x/s-anzeige/1?a=1&amp;b=2">Lampe</a>')
        self.assertEqual(kb.to_plain(text), "🆕 Anna & <Co> — Lampe")
        api = kb.TelegramAPI("123:abc")
        sent = []
        api.call = lambda method, **params: sent.append(params) or (None if "parse_mode" in params else {"message_id": 3})
        self.assertEqual(api.send("1", text), 3, "если HTML не прошёл — уходит простым текстом")
        self.assertEqual(sent[-1]["text"], "🆕 Anna & <Co> — Lampe")
        parts = kb.TelegramAPI._split("\n".join(kb.plink(i, f"Name {i}") for i in range(400)))
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(x) <= 3900 and "\x02" not in kb.LINK_RE.sub("", x) for x in parts),
                        "длинное сообщение режется по строкам, ссылки целые")

    def test_41_accounts_like_user(self):
        names = ["R H", "Stefanie Werner", "MNT", "Dirk Butzheinen", "RALF", "A.O", "Lisa Krone", "privater Nutzer",
                 "WiYa", "Matthias", "AL", "Corinna", "Daniela Haas", "M. H.", "Kristin", "Silva Keberle", "Holger",
                 "Inge", "M.L.", "R.A.", "Jasmin", "L.P.", "Nd", "Caro", "E.V.", "Franzi F.", "Gudrun Butler ,",
                 "Traub Andreas", "Smago", "O. Sch.", "Privat", "Familie", "Weber", "M.Wiegert", "Robert",
                 "Sabine Khan", "Tanja", "Avvuran", "Frank", "Hoang", "TAVIRP"]
        with tempfile.TemporaryDirectory() as tmp:
            bot = kb.Bot(dict(CFG, data_dir=tmp, allowed_chat_ids=["1"], telegram_token="x"))
            tg = bot.tg = FakeTG()
            for i, n in enumerate(names):
                bot.state["watch"][str(10000000 + i)] = {"name": n, "note": "@QwertyIand" if n == "Privat" else "",
                                                         "seen": ["1"] * (i % 7), "next": 9e12, "fails": 0}
            seen = set()
            for page in range(3):
                bot.screen_monitor("1", page=page)
                self.assertLessEqual(sum(len(r) for r in tg.buttons), 30)
                self.assertLess(len(tg.sent[-1]), 2000)
                seen |= {b["callback_data"] for r in tg.buttons for b in r if b["callback_data"].startswith("w:card:")}
            self.assertEqual(len(seen), 41, "все 41 аккаунт доступны на 3 страницах")
            bot.pool.shutdown()
