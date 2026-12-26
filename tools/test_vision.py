"""Unit tests for Gemini Vision plate extraction, usage tracking, and bot photo handlers.

Run with:
    .botenv/bin/python -m unittest discover -s tools -p "test_*.py" -v
"""

import asyncio
import datetime
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from google.genai import errors as genai_errors
from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import bot  # noqa: E402
from utils import vision  # noqa: E402
from utils.vision_usage import VisionUsageManager  # noqa: E402


def _make_image_bytes(size=(1600, 900), mode="RGBA", fmt="PNG", exif_orientation=None) -> bytes:
    img = Image.new(mode, size, (200, 180, 50, 255) if mode == "RGBA" else (200, 180, 50))
    buf = io.BytesIO()
    if exif_orientation is not None:
        exif = img.getexif()
        exif[274] = exif_orientation  # Orientation tag
        img.save(buf, format=fmt, exif=exif)
    else:
        img.save(buf, format=fmt)
    return buf.getvalue()


class TestPlateHelpers(unittest.TestCase):
    def test_format_plate(self):
        self.assertEqual(vision.format_plate("40430501"), "404-30-501")
        self.assertEqual(vision.format_plate("1234567"), "12-345-67")
        self.assertEqual(vision.format_plate("123456"), "123-456")
        self.assertEqual(vision.format_plate("1008"), "1008")
        self.assertEqual(vision.format_plate("12-345-67"), "12-345-67")

    def test_normalize_plates(self):
        raw = [
            "404-30-501",
            "40430501",        # duplicate
            "050-1234567",     # 10-digit phone -> excluded
            "12",              # too short -> excluded
            "IL 12 345 67",    # letters/spaces stripped -> 1234567
            None,
            "123456789",       # 9 digits -> excluded
            "870",             # valid 3-digit plate
        ]
        self.assertEqual(vision.normalize_plates(raw), ["40430501", "1234567", "870"])

        # Cap max plates per image
        many = [str(1000000 + i) for i in range(15)]
        self.assertEqual(len(vision.normalize_plates(many)), vision.MAX_PLATES_PER_IMAGE)

    def test_parse_plates_response(self):
        self.assertEqual(vision.parse_plates_response('{"plates": ["12-345-67", "40430501"], "special_plates": []}'), ["1234567", "40430501"])
        self.assertEqual(vision.parse_plates_response('{"plates": []}'), [])
        self.assertEqual(vision.parse_plates_response('```json\n{"plates": ["1234567"]}\n```'), ["1234567"])
        plates, special = vision.parse_vision_response(
            '{"plates": [], "special_plates": [{"type": "police", "text": "13-013-מ"}, {"type": "military", "text": "123456-צ"}]}'
        )
        self.assertEqual(plates, [])
        self.assertEqual(len(special), 2)
        self.assertEqual(special[0]["type"], "police")
        self.assertEqual(special[1]["type"], "military")
        with self.assertRaises(vision.VisionParseError):
            vision.parse_plates_response("")
        with self.assertRaises(vision.VisionParseError):
            vision.parse_plates_response("not json")
        with self.assertRaises(vision.VisionParseError):
            vision.parse_plates_response('{"wrong_key": []}')

    def test_prepare_image_resizes_converts_and_transposes_exif(self):
        # RGBA PNG larger than 1024 -> RGB JPEG max side <= 1024
        raw = _make_image_bytes(size=(2000, 1000), mode="RGBA", fmt="PNG")
        out = vision.prepare_image(raw, max_side=1024, quality=85)
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertEqual(im.mode, "RGB")
            self.assertEqual(im.size, (1024, 512))

        # EXIF orientation 6 (90° CW) swaps width & height
        rotated = _make_image_bytes(size=(800, 400), mode="RGB", fmt="JPEG", exif_orientation=6)
        out_rot = vision.prepare_image(rotated, max_side=1024)
        with Image.open(io.BytesIO(out_rot)) as im:
            self.assertEqual(im.size, (400, 800))

        with self.assertRaises(vision.VisionError):
            vision.prepare_image(b"not an image")
        with self.assertRaises(vision.VisionError):
            vision.prepare_image(b"x" * (vision.MAX_IMAGE_BYTES + 1))


class TestVisionExtraction(unittest.IsolatedAsyncioTestCase):
    async def test_extract_success(self):
        fake_resp = SimpleNamespace(
            text='{"plates": ["404-30-501"]}',
            usage_metadata=SimpleNamespace(prompt_token_count=900, candidates_token_count=18),
        )
        fake_client = MagicMock()
        fake_client.aio.models.generate_content = AsyncMock(return_value=fake_resp)

        res = await vision.extract_plates_from_image(
            _make_image_bytes(size=(400, 200), mode="RGB", fmt="JPEG"),
            client=fake_client,
            model="gemini-3.5-flash-lite",
        )
        self.assertEqual(res["plates"], ["40430501"])
        self.assertEqual(res["input_tokens"], 900)
        self.assertEqual(res["output_tokens"], 18)
        self.assertGreaterEqual(res["latency_ms"], 0)

    async def test_extract_rate_limit_429(self):
        fake_client = MagicMock()
        err = genai_errors.APIError(429, {"error": {"message": "RESOURCE_EXHAUSTED"}})
        fake_client.aio.models.generate_content = AsyncMock(side_effect=err)

        with self.assertRaises(vision.VisionRateLimitError):
            await vision.extract_plates_from_image(
                _make_image_bytes(size=(200, 100), mode="RGB", fmt="JPEG"),
                client=fake_client,
            )

    async def test_extract_503_retries_once_then_succeeds(self):
        fake_resp = SimpleNamespace(
            text='{"plates": ["1234567"]}',
            usage_metadata=SimpleNamespace(prompt_token_count=500, candidates_token_count=12),
        )
        err503 = genai_errors.APIError(503, {"error": {"message": "UNAVAILABLE"}})
        fake_client = MagicMock()
        fake_client.aio.models.generate_content = AsyncMock(side_effect=[err503, fake_resp])

        res = await vision.extract_plates_from_image(
            _make_image_bytes(size=(200, 100), mode="RGB", fmt="JPEG"),
            client=fake_client,
            retry_delay=0.01,
        )
        self.assertEqual(res["plates"], ["1234567"])
        self.assertEqual(fake_client.aio.models.generate_content.await_count, 2)

    async def test_extract_503_retries_once_then_fails(self):
        err503 = genai_errors.APIError(503, {"error": {"message": "UNAVAILABLE"}})
        fake_client = MagicMock()
        fake_client.aio.models.generate_content = AsyncMock(side_effect=[err503, err503])

        with self.assertRaises(vision.VisionUnavailableError):
            await vision.extract_plates_from_image(
                _make_image_bytes(size=(200, 100), mode="RGB", fmt="JPEG"),
                client=fake_client,
                retry_delay=0.01,
            )
        self.assertEqual(fake_client.aio.models.generate_content.await_count, 2)

    async def test_extract_timeout(self):
        async def slow(*args, **kwargs):
            await asyncio.sleep(1.0)

        fake_client = MagicMock()
        fake_client.aio.models.generate_content = slow

        with self.assertRaises(vision.VisionTimeoutError):
            await vision.extract_plates_from_image(
                _make_image_bytes(size=(200, 100), mode="RGB", fmt="JPEG"),
                timeout=0.05,
                client=fake_client,
            )

    async def test_not_configured(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            self.assertFalse(vision.is_vision_enabled())
            with self.assertRaises(vision.VisionNotConfiguredError):
                await vision.extract_plates_from_image(_make_image_bytes(size=(100, 100), mode="RGB", fmt="JPEG"))


class TestVisionUsageManager(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db_path = self.tmp.name
        # Create users table to test username join in /stats
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT)")
            conn.execute("INSERT INTO users (id, username) VALUES (100, 'alice'), (200, 'bob')")
            conn.commit()
        self.mgr = VisionUsageManager(
            db_path=self.db_path,
            user_per_minute=2,
            user_per_day=4,
            max_daily_images=5,
        )

    def tearDown(self):
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    def test_per_user_minute_and_daily_limits_and_admin_exempt(self):
        t0 = datetime.datetime(2026, 12, 26, 12, 0, 0)
        # First 2 calls allowed
        self.assertTrue(self.mgr.check_quota(100, is_admin=False, now=t0).allowed)
        self.mgr.record(100, "ok", now=t0)
        self.assertTrue(self.mgr.check_quota(100, is_admin=False, now=t0 + datetime.timedelta(seconds=10)).allowed)
        self.mgr.record(100, "ok", now=t0 + datetime.timedelta(seconds=10))

        # 3rd call in same minute blocked for regular user
        dec = self.mgr.check_quota(100, is_admin=False, now=t0 + datetime.timedelta(seconds=20))
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.reason, "user_minute")

        # Admin is exempt from per-user limits
        self.assertTrue(self.mgr.check_quota(100, is_admin=True, now=t0 + datetime.timedelta(seconds=20)).allowed)

        # After 2 minutes, user can call 2 more times -> hits daily cap of 4
        t1 = t0 + datetime.timedelta(minutes=2)
        self.mgr.record(100, "ok", now=t1)
        self.mgr.record(100, "no_plate", now=t1 + datetime.timedelta(seconds=5))
        # After another 2 minutes, minute quota is clear but daily quota (4) is hit
        dec_day = self.mgr.check_quota(100, is_admin=False, now=t1 + datetime.timedelta(minutes=2))
        self.assertFalse(dec_day.allowed)
        self.assertEqual(dec_day.reason, "user_daily")

    def test_global_daily_cap_and_alerts(self):
        t0 = datetime.datetime(2026, 12, 26, 10, 0, 0)
        # max_daily_images = 5 -> 80% is 4, 100% is 5
        for i in range(3):
            self.mgr.record(100 + i, "ok", now=t0)
        self.assertEqual(self.mgr.check_daily_alert(now=t0)[0], None)

        # 4th image triggers 80% warning once
        self.mgr.record(200, "ok", now=t0)
        self.assertEqual(self.mgr.check_daily_alert(now=t0), ("warn_80", 4, 5))
        self.assertEqual(self.mgr.check_daily_alert(now=t0)[0], None)  # not repeated same day

        # rate_limited rows must NOT count toward global daily cap
        self.mgr.record(200, "rate_limited", now=t0)
        self.assertTrue(self.mgr.check_quota(300, is_admin=False, now=t0).allowed)

        # 5th image triggers 100% limit once and blocks everyone
        self.mgr.record(201, "ok", now=t0)
        self.assertEqual(self.mgr.check_daily_alert(now=t0), ("limit", 5, 5))
        self.assertEqual(self.mgr.check_daily_alert(now=t0)[0], None)
        dec = self.mgr.check_quota(300, is_admin=True, now=t0)
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.reason, "global_daily")

        # Next day resets quota
        tomorrow = t0 + datetime.timedelta(days=1)
        self.assertTrue(self.mgr.check_quota(300, is_admin=False, now=tomorrow).allowed)

    def test_file_unique_id_cache(self):
        self.assertIsNone(self.mgr.get_cached_plates("uniq_1"))
        self.mgr.cache_plates("uniq_1", ["40430501"])
        self.assertEqual(self.mgr.get_cached_plates("uniq_1"), ["40430501"])

    def test_inflight_reservation_and_rate_limit_notify_cooldown(self):
        t0 = datetime.datetime(2026, 12, 26, 12, 0, 0)
        # user_per_minute = 2: reserving 2 in-flight slots blocks a 3rd concurrent request
        self.assertTrue(self.mgr.reserve_quota(100, is_admin=False, now=t0).allowed)
        self.assertTrue(self.mgr.reserve_quota(100, is_admin=False, now=t0).allowed)
        dec3 = self.mgr.reserve_quota(100, is_admin=False, now=t0)
        self.assertFalse(dec3.allowed)
        self.assertEqual(dec3.reason, "user_minute")

        # Releasing one slot frees capacity again
        self.mgr.release_quota(100)
        self.assertTrue(self.mgr.reserve_quota(100, is_admin=False, now=t0).allowed)
        self.mgr.release_quota(100)
        self.mgr.release_quota(100)

        # Rate-limit notification cooldown fires once per window
        self.assertTrue(self.mgr.should_notify_rate_limit(100))
        self.assertFalse(self.mgr.should_notify_rate_limit(100))
        self.assertTrue(self.mgr.should_notify_rate_limit(200))

        # Media group dedup
        self.assertFalse(self.mgr.is_duplicate_media_group("grp1"))
        self.assertTrue(self.mgr.is_duplicate_media_group("grp1"))
        self.assertFalse(self.mgr.is_duplicate_media_group(None))

    def test_stats_aggregation_and_html(self):
        now = datetime.datetime(2026, 12, 26, 18, 0, 0)
        # Today: 2 ok, 1 no_plate
        self.mgr.record(100, "ok", input_tokens=1000, output_tokens=20, latency_ms=1000, plates_found=1, now=now)
        self.mgr.record(100, "ok", input_tokens=1200, output_tokens=20, latency_ms=1400, plates_found=1, now=now)
        self.mgr.record(200, "no_plate", input_tokens=800, output_tokens=10, latency_ms=900, plates_found=0, now=now)
        # 5 days ago: 1 error
        self.mgr.record(200, "error", input_tokens=0, output_tokens=0, latency_ms=0, plates_found=0, now=now - datetime.timedelta(days=5))
        # 20 days ago: 1 ok
        self.mgr.record(300, "ok", input_tokens=1000, output_tokens=20, latency_ms=1100, plates_found=1, now=now - datetime.timedelta(days=20))

        s = self.mgr.get_stats(now=now)
        self.assertEqual(s["today"]["total"], 3)
        self.assertEqual(s["today"]["ok"], 2)
        self.assertEqual(s["7d"]["total"], 4)
        self.assertEqual(s["30d"]["total"], 5)
        self.assertEqual(s["top_users"][0]["user_id"], 100)
        self.assertEqual(s["top_users"][0]["username"], "alice")

        html_out = self.mgr.format_stats_html(now=now)
        self.assertIn("סטטיסטיקת זיהוי תמונות", html_out)
        self.assertIn("@alice", html_out)
        self.assertIn("300", html_out)


class TestBotPhotoHandlers(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.mgr = VisionUsageManager(db_path=self.tmp.name, user_per_minute=2, user_per_day=5, max_daily_images=10)
        self.orig_mgr = bot.vision_usage
        bot.vision_usage = self.mgr

    def tearDown(self):
        bot.vision_usage = self.orig_mgr
        if os.path.exists(self.tmp.name):
            os.remove(self.tmp.name)

    def _make_photo_update(self, user_id=123, username="tester", file_unique_id="u1"):
        status_msg = MagicMock()
        status_msg.edit_text = AsyncMock()

        tg_file = MagicMock()
        tg_file.download_as_bytearray = AsyncMock(return_value=bytearray(b"fakejpeg"))

        photo = MagicMock()
        photo.file_unique_id = file_unique_id
        photo.file_size = 50_000
        photo.get_file = AsyncMock(return_value=tg_file)

        msg = MagicMock()
        msg.photo = [photo]
        msg.media_group_id = None
        msg.from_user = SimpleNamespace(id=user_id, username=username, first_name="Test")
        msg.reply_text = AsyncMock(return_value=status_msg)
        msg.reply_chat_action = AsyncMock()

        upd = MagicMock()
        upd.message = msg
        return upd, status_msg

    async def test_photo_when_vision_disabled(self):
        upd, _ = self._make_photo_update()
        ctx = MagicMock()
        with patch.object(bot, "is_vision_enabled", return_value=False), \
             patch.object(bot, "add_log", new=AsyncMock()):
            await bot.check_photo(upd, ctx)
        upd.message.reply_text.assert_awaited_once()
        self.assertIn("אינו מופעל", upd.message.reply_text.await_args.args[0])

    async def test_photo_single_plate_and_cache(self):
        fake_data = {
            "plate": 40430501,
            "basic": {"mispar_rechev": 40430501, "tozeret_nm": "סובארו", "kinuy_mishari": "FORESTER", "shnat_yitzur": 2018},
            "model": {},
            "vehicle_type": "private",
            "status": "active",
            "is_disabled": 1,
        }
        vision_res = {"plates": ["40430501"], "input_tokens": 1000, "output_tokens": 20, "latency_ms": 500}

        upd1, status1 = self._make_photo_update(file_unique_id="same_photo")
        upd2, status2 = self._make_photo_update(file_unique_id="same_photo")
        ctx = MagicMock()

        with patch.object(bot, "is_vision_enabled", return_value=True), \
             patch.object(bot, "extract_plates_from_image", new=AsyncMock(return_value=vision_res)) as mock_extract, \
             patch.object(bot, "_get_cached_or_fetch", new=AsyncMock(return_value=fake_data)), \
             patch.object(bot, "add_log", new=AsyncMock()):
            await bot.check_photo(upd1, ctx)
            await bot.check_photo(upd2, ctx)

        # Gemini called only once thanks to file_unique_id cache
        self.assertEqual(mock_extract.await_count, 1)
        edited_text = status1.edit_text.await_args.args[0]
        self.assertIn("404-30-501", edited_text)
        self.assertIn("FORESTER", edited_text)
        self.assertIn("404-30-501", status2.edit_text.await_args.args[0])

    async def test_photo_multiple_plates_and_pick_callback(self):
        vision_res = {"plates": ["40430501", "1234567"], "input_tokens": 1000, "output_tokens": 30, "latency_ms": 600}
        upd, status_msg = self._make_photo_update(file_unique_id="multi_1")
        ctx = MagicMock()

        with patch.object(bot, "is_vision_enabled", return_value=True), \
             patch.object(bot, "extract_plates_from_image", new=AsyncMock(return_value=vision_res)), \
             patch.object(bot, "add_log", new=AsyncMock()):
            await bot.check_photo(upd, ctx)

        kb = status_msg.edit_text.await_args.kwargs["reply_markup"]
        callbacks = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertEqual(callbacks, ["pick|40430501", "pick|1234567"])

        # Simulate clicking pick|40430501
        fake_data = {
            "plate": 40430501,
            "basic": {"mispar_rechev": 40430501, "tozeret_nm": "סובארו", "kinuy_mishari": "FORESTER", "shnat_yitzur": 2018},
            "model": {},
            "vehicle_type": "private",
            "status": "active",
            "is_disabled": 0,
        }
        q = MagicMock()
        q.data = "pick|40430501"
        q.from_user = SimpleNamespace(id=123, username="tester")
        q.answer = AsyncMock()
        q.edit_message_text = AsyncMock()
        cb_upd = MagicMock()
        cb_upd.callback_query = q

        with patch.object(bot, "_get_cached_or_fetch", new=AsyncMock(return_value=fake_data)), \
             patch.object(bot, "add_log", new=AsyncMock()):
            await bot.on_pick_plate(cb_upd, ctx)

        self.assertIn("404-30-501", q.edit_message_text.await_args.args[0])
        self.assertIn("FORESTER", q.edit_message_text.await_args.args[0])

    async def test_stats_command_admin_only(self):
        ctx = MagicMock()
        with patch.object(bot, "ADMIN_ID", "999"):
            # Non-admin ignored
            upd_non = MagicMock()
            upd_non.message.from_user = SimpleNamespace(id=123)
            upd_non.message.reply_text = AsyncMock()
            await bot.stats(upd_non, ctx)
            upd_non.message.reply_text.assert_not_awaited()

            # Admin receives HTML summary
            upd_adm = MagicMock()
            upd_adm.message.from_user = SimpleNamespace(id=999)
            upd_adm.message.reply_text = AsyncMock()
            await bot.stats(upd_adm, ctx)
            upd_adm.message.reply_text.assert_awaited_once()
            self.assertIn("סטטיסטיקת זיהוי תמונות", upd_adm.message.reply_text.await_args.args[0])

    async def test_invalid_callback_plate_and_album_dedup(self):
        ctx = MagicMock()
        # Malformed / out-of-range callback plates are ignored without calling API
        for bad_data in ("pick|-1", "pick|99999999999", "pick|12"):
            q = MagicMock()
            q.data = bad_data
            q.answer = AsyncMock()
            q.edit_message_text = AsyncMock()
            upd = MagicMock()
            upd.callback_query = q
            with patch.object(bot, "_get_cached_or_fetch", new=AsyncMock()) as mock_fetch:
                await bot.on_pick_plate(upd, ctx)
            mock_fetch.assert_not_awaited()
            q.edit_message_text.assert_not_awaited()

        # Duplicate media_group_id in an album is ignored
        upd1, _ = self._make_photo_update(file_unique_id="alb1")
        upd2, _ = self._make_photo_update(file_unique_id="alb2")
        upd1.message.media_group_id = "album_42"
        upd2.message.media_group_id = "album_42"
        vision_res = {"plates": [], "input_tokens": 500, "output_tokens": 5, "latency_ms": 200}
        with patch.object(bot, "is_vision_enabled", return_value=True), \
             patch.object(bot, "extract_plates_from_image", new=AsyncMock(return_value=vision_res)) as mock_ex, \
             patch.object(bot, "add_log", new=AsyncMock()):
            await bot.check_photo(upd1, ctx)
            await bot.check_photo(upd2, ctx)
        self.assertEqual(mock_ex.await_count, 1)

    async def test_special_plates_photo_and_text(self):
        ctx = MagicMock()
        # Police photo -> explains no public data, does NOT query data.gov.il
        upd_pol, status_pol = self._make_photo_update(file_unique_id="pol_1")
        vision_pol = {
            "plates": [],
            "special_plates": [{"type": "police", "text": "13-013-מ"}],
            "input_tokens": 1000,
            "output_tokens": 30,
            "latency_ms": 500,
        }
        with patch.object(bot, "is_vision_enabled", return_value=True), \
             patch.object(bot, "extract_plates_from_image", new=AsyncMock(return_value=vision_pol)), \
             patch.object(bot, "_get_cached_or_fetch", new=AsyncMock()) as mock_gov, \
             patch.object(bot, "add_log", new=AsyncMock()):
            await bot.check_photo(upd_pol, ctx)
        mock_gov.assert_not_awaited()
        txt = status_pol.edit_text.await_args.args[0]
        self.assertIn("משטרה", txt)
        self.assertIn("13-013-מ", txt)

        # Military plate sent as text -> friendly explanation
        upd_mil = MagicMock()
        upd_mil.message.text = "123456-צ"
        upd_mil.message.from_user = SimpleNamespace(id=123, username="tester")
        upd_mil.message.reply_text = AsyncMock()
        with patch.object(bot, "getData", new=AsyncMock()) as mock_gov2, \
             patch.object(bot, "add_log", new=AsyncMock()):
            await bot.check_plate(upd_mil, ctx)
        mock_gov2.assert_not_awaited()
        self.assertIn("צבאי", upd_mil.message.reply_text.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
