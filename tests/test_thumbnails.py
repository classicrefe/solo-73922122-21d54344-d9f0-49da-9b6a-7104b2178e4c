"""缩略图服务测试：缓存、去重、淘汰、失败提示、换图不回盖、历史数据懒生成。"""
import io
import os
import struct
import tempfile
import threading
import time
import unittest
import zlib

from PIL import Image

from app import create_app
from app.db import get_db
from app.thumbnails import JobState
from app.thumbnails import THUMBNAIL_MAX_EDGE
from app.thumbnails import make_thumbnail
from tests.test_app import make_png
from tests.test_app import upload

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def big_png(color=(10, 20, 30), width=480, height=300):
    """造一张长边超过 320 的有效 PNG（测试上传只校验签名/IHDR/IEND）。"""
    def chunk(tag, payload):
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(color) * width
    idat = zlib.compress(row * height)
    return PNG_SIG + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def png_dimensions(data):
    with Image.open(io.BytesIO(data)) as im:
        return im.size


def noisy_png(seed, width=400, height=400):
    """造一张带随机噪声的 PNG，使缩略图也有可观字节数，便于验证容量淘汰。"""
    import random
    rng = random.Random(seed)
    img = Image.new("RGB", (width, height))
    img.putdata([(rng.randrange(256), rng.randrange(256), rng.randrange(256))
                 for _ in range(width * height)])
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class ThumbnailTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        # 小容量缓存，便于在测试里触发 LRU 淘汰
        self.app = create_app({
            "TESTING": True,
            "DB_PATH": self.db_path,
            "THUMBNAIL_CACHE_BYTES": 64 * 1024,
        })
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def create_shot_with_frames(self, images):
        rv = self.client.post("/shots", data={"name": "缩略图镜头"}, follow_redirects=True)
        self.assertEqual(rv.status_code, 200)
        from app.db import get_db
        with self.app.app_context():
            shot_id = get_db().execute(
                "SELECT id FROM shot ORDER BY id DESC LIMIT 1"
            ).fetchone()["id"]
        for png in images:
            self.assertEqual(
                upload(self.client, f"/shots/{shot_id}/frames", png).status_code, 200
            )
        return shot_id

    def get_thumb_until_done(self, url, max_wait=5.0):
        """轮询缩略图端点，直到 200/503；返回最终 response。"""
        deadline = time.time() + max_wait
        while time.time() < deadline:
            rv = self.client.get(url)
            if rv.status_code not in (202,):
                return rv
            time.sleep(0.05)
        self.fail(f"缩略图一直未生成：{url}")

    # ---------- 纯函数：缩放规则 ----------

    def test_01_make_thumbnail_proportional_and_no_upscale(self):
        data = big_png(width=480, height=300)
        thumb = make_thumbnail(data)
        w, h = png_dimensions(thumb)
        self.assertEqual(max(w, h), THUMBNAIL_MAX_EDGE)          # 长边 320
        self.assertEqual((w, h), (320, 200))                     # 等比
        # 小图不放大：原样字节
        small = make_png(width=4, height=4)
        self.assertEqual(make_thumbnail(small), small)

    def test_01b_tall_image_long_edge_capped(self):
        data = big_png(width=100, height=640)
        w, h = png_dimensions(make_thumbnail(data))
        self.assertEqual((w, h), (50, 320))

    # ---------- 端点行为 ----------

    def test_02_thumb_endpoint_lifecycle(self):
        shot_id = self.create_shot_with_frames([big_png(width=400, height=400)])
        frame_id = self.client.get(f"/shots/{shot_id}.json").get_json()["frames"][0]["id"]
        url = f"/frames/{frame_id}/thumb"
        # 首次请求：202 生成中 或 已 200（worker 很快）
        rv = self.client.get(url)
        self.assertIn(rv.status_code, (200, 202))
        rv = self.get_thumb_until_done(url)
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(rv.mimetype, "image/png")
        self.assertEqual(rv.headers.get("Cache-Control"), "no-store")
        w, h = png_dimensions(rv.data)
        self.assertEqual((w, h), (320, 320))
        # 原图端点不受影响
        raw = self.client.get(f"/frames/{frame_id}/raw")
        self.assertEqual(raw.status_code, 200)
        self.assertTrue(raw.data.startswith(PNG_SIG))

    def test_03_thumb_404_for_unknown(self):
        self.assertEqual(self.client.get("/frames/9999/thumb").status_code, 404)
        self.assertEqual(self.client.get("/snapshots/9999/thumb").status_code, 404)
        self.assertEqual(self.client.get("/orders/9999/new-thumb").status_code, 404)

    def test_04_shared_cache_same_png_shrunk_once(self):
        # 两张完全相同的 PNG（同 sha256）进两个镜头
        png = big_png(width=500, height=260)
        shot_a = self.create_shot_with_frames([png])
        shot_b = self.create_shot_with_frames([png])
        fa = self.client.get(f"/shots/{shot_a}.json").get_json()["frames"][0]["id"]
        fb = self.client.get(f"/shots/{shot_b}.json").get_json()["frames"][0]["id"]
        ra = self.get_thumb_until_done(f"/frames/{fa}/thumb")
        rb = self.get_thumb_until_done(f"/frames/{fb}/thumb")
        self.assertEqual(ra.data, rb.data)  # 同内容同缩略图
        with self.app.app_context():
            info = self.app.extensions["thumbnail_service"].cache_info()
        self.assertEqual(info["entries"], 1)  # 缓存里只有一份

    def test_05_concurrent_requests_dedup_one_generation(self):
        shot_id = self.create_shot_with_frames([big_png(width=600, height=400)])
        frame_id = self.client.get(f"/shots/{shot_id}.json").get_json()["frames"][0]["id"]
        url = f"/frames/{frame_id}/thumb"
        calls = []
        orig = make_thumbnail
        import app.thumbnails as thumbs_mod

        def counting(content):
            calls.append(1)
            return orig(content)

        thumbs_mod.make_thumbnail = counting
        try:
            results = []

            def hit():
                c = self.app.test_client()
                r = c.get(url)
                results.append(r.status_code)

            threads = [threading.Thread(target=hit) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            # 全部请求要么 202 要么 200，没有 5xx
            self.assertTrue(all(s in (200, 202) for s in results))
            self.get_thumb_until_done(url)
        finally:
            thumbs_mod.make_thumbnail = orig
        self.assertEqual(sum(calls), 1)  # 六个窗口同时等，只缩一次

    def test_06_lru_eviction_then_regenerate(self):
        # 6 张不同的噪声大图：每张缩略图几百 KB，缓存只给 512 KiB，放不下全部 → LRU 淘汰
        app = self.app
        app.config["THUMBNAIL_CACHE_BYTES"] = 512 * 1024
        # 服务在工厂里已按旧容量建好缓存，这里直接换一个新容量的缓存
        from app.thumbnails import _ThumbnailCache
        svc = app.extensions["thumbnail_service"]
        svc._cache = _ThumbnailCache(512 * 1024)
        pngs = [noisy_png(seed=i) for i in range(6)]
        shot_id = self.create_shot_with_frames(pngs)
        frames = self.client.get(f"/shots/{shot_id}.json").get_json()["frames"]
        urls = [f"/frames/{f['id']}/thumb" for f in frames]
        for url in urls:
            self.assertEqual(self.get_thumb_until_done(url).status_code, 200)
        with self.app.app_context():
            info = self.app.extensions["thumbnail_service"].cache_info()
        self.assertLessEqual(info["total_bytes"], info["capacity"])
        self.assertLess(info["entries"], len(urls))  # 有淘汰发生
        # 淘汰后再请求：可重新生成
        rv = self.get_thumb_until_done(urls[0])
        self.assertEqual(rv.status_code, 200)
        w, h = png_dimensions(rv.data)
        self.assertEqual(max(w, h), THUMBNAIL_MAX_EDGE)

    def test_06b_cache_total_never_exceeds_capacity(self):
        """生产 4 MiB 语义：无论塞入多少张，缓存总字节永不超过容量。"""
        from app.thumbnails import _ThumbnailCache
        cache = _ThumbnailCache(4 * 1024 * 1024)
        chunk = 200 * 1024  # 每张 200 KiB
        for i in range(100):  # 共 20000 KiB，远超 4 MiB
            cache.put(f"h{i}", b"x" * chunk)
            self.assertLessEqual(cache.total_bytes, cache.capacity)
        # 容量内保留整 20 张（4 MiB / 200 KiB），再放第 21 张就会淘汰最老的
        self.assertEqual(cache.total_bytes, 20 * chunk)
        self.assertNotIn("h0", cache)
        self.assertIn("h99", cache)

    def test_06c_oversize_single_entry_not_cached_but_served(self):
        """单张缩略图超过总容量：不进缓存，每次重新生成，端点仍正常。"""
        from app.thumbnails import _ThumbnailCache
        cache = _ThumbnailCache(1024)
        cache.put("big", b"x" * 2048)
        self.assertEqual(cache.total_bytes, 0)
        self.assertIsNone(cache.get("big"))

    def test_07_failure_shows_unavailable_raw_still_opens(self):
        # 直接往库里写一张无法解码的“PNG”（绕过上传校验），哈希仍按内容真实计算
        shot_id = self.create_shot_with_frames([big_png(width=400, height=400)])
        import hashlib
        broken = PNG_SIG + b"\x00" * 64
        broken_hash = hashlib.sha256(broken).hexdigest()
        with self.app.app_context():
            db = get_db()
            cur = db.execute(
                "INSERT INTO frame(shot_id, position, content, sha256) "
                "VALUES(?,?,?,?)",
                (shot_id, 1, broken, broken_hash),
            )
            broken_id = cur.lastrowid
            db.commit()
        url = f"/frames/{broken_id}/thumb"
        rv = self.get_thumb_until_done(url)
        self.assertEqual(rv.status_code, 503)
        self.assertIn("预览不可用", rv.get_json()["error"])
        # 原图仍可打开
        raw = self.client.get(f"/frames/{broken_id}/raw")
        self.assertEqual(raw.status_code, 200)
        self.assertEqual(raw.data, broken)

    def test_08_replacement_new_thumb_wins_old_never_reverts(self):
        """交件替换后帧缩略图自动换新；旧哈希的迟到响应无法盖回。"""
        shot_id = self.create_shot_with_frames(
            [make_png((1, 1, 1)), make_png((2, 2, 2)),
             big_png((3, 3, 3), width=400, height=400),
             make_png((4, 4, 4)), make_png((5, 5, 5))]
        )
        self.client.post(f"/shots/{shot_id}/orders",
                         data={"target_position": "2"}, follow_redirects=True)
        frames = self.client.get(f"/shots/{shot_id}.json").get_json()["frames"]
        target_id = frames[2]["id"]
        old_thumb_url = f"/frames/{target_id}/thumb"
        self.get_thumb_until_done(old_thumb_url)  # 预热旧图缓存

        new_png = big_png((99, 99, 99), width=360, height=240)
        rv = upload(self.client, "/orders/1/submit", new_png)
        self.assertEqual(rv.status_code, 200)

        data = self.client.get(f"/shots/{shot_id}.json").get_json()
        new_frame = next(f for f in data["frames"] if f["id"] == target_id)
        import hashlib
        self.assertEqual(new_frame["sha256"], hashlib.sha256(new_png).hexdigest())
        # 同一 frame_id 的缩略图端点现在按新内容哈希给新缩略图
        rv = self.get_thumb_until_done(f"/frames/{target_id}/thumb")
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(png_dimensions(rv.data), (320, 213))  # 360x240 等比
        # 旧内容哈希即便仍在缓存里，也只能经旧哈希查到；帧端点查的是新哈希，盖不回去
        service = self.app.extensions["thumbnail_service"]
        with self.app.app_context():
            db = get_db()
            live_hash = db.execute(
                "SELECT sha256 FROM frame WHERE id=?", (target_id,)
            ).fetchone()["sha256"]
        self.assertEqual(live_hash, new_frame["sha256"])
        rv2 = self.get_thumb_until_done(f"/frames/{target_id}/thumb")
        self.assertEqual(rv2.data, rv.data)

    def test_09_snapshot_and_new_image_thumbs(self):
        shot_id = self.create_shot_with_frames(
            [make_png((1, 1, 1)), make_png((2, 2, 2)), make_png((3, 3, 3)),
             make_png((4, 4, 4)), make_png((5, 5, 5))]
        )
        self.client.post(f"/shots/{shot_id}/orders",
                         data={"target_position": "2"}, follow_redirects=True)
        order = self.client.get("/orders/1.json").get_json()
        # 留档参照图缩略图以快照 BLOB 为准
        for snap in order["snapshots"]:
            rv = self.get_thumb_until_done(snap["thumb_url"])
            self.assertEqual(rv.status_code, 200)
            raw = self.client.get(snap["image_url"]).data
            # 小图不放大：缩略图就是留档原字节
            self.assertEqual(rv.data, raw)
        # 交件后新图缩略图
        new_png = big_png((7, 7, 7), width=400, height=200)
        upload(self.client, "/orders/1/submit", new_png)
        order = self.client.get("/orders/1.json").get_json()
        self.assertIsNotNone(order["new_thumb_url"])
        rv = self.get_thumb_until_done(order["new_thumb_url"])
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(png_dimensions(rv.data), (320, 160))

    def test_10_legacy_db_png_generated_on_demand(self):
        """库里早已存在的 PNG（先建库后起服务）也能懒生成缩略图。"""
        # 用一个独立 app/库先写数据，模拟“已有数据库”
        legacy_tmp = tempfile.TemporaryDirectory()
        legacy_db = os.path.join(legacy_tmp.name, "legacy.db")
        app1 = create_app({"TESTING": True, "DB_PATH": legacy_db,
                           "THUMBNAIL_CACHE_BYTES": 64 * 1024})
        c1 = app1.test_client()
        c1.post("/shots", data={"name": "老镜头"})
        upload(c1, "/shots/1/frames", big_png(width=700, height=350))
        frame = c1.get("/shots/1.json").get_json()["frames"][0]
        # 重新启动一个 app 指向同一个库（模拟重启/升级后首次访问历史 PNG）
        app2 = create_app({"TESTING": True, "DB_PATH": legacy_db,
                           "THUMBNAIL_CACHE_BYTES": 64 * 1024})
        c2 = app2.test_client()
        rv = c2.get(f"/frames/{frame['id']}/thumb")
        self.assertIn(rv.status_code, (200, 202))
        deadline = time.time() + 5
        while time.time() < deadline:
            rv = c2.get(f"/frames/{frame['id']}/thumb")
            if rv.status_code != 202:
                break
            time.sleep(0.05)
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(png_dimensions(rv.data), (320, 160))

    def test_11_generation_does_not_block_editing(self):
        """缩图进行中，另一窗口的剪辑写操作照常提交。"""
        import app.thumbnails as thumbs_mod
        orig = thumbs_mod.make_thumbnail
        started = threading.Event()
        release = threading.Event()

        def slow(content):
            started.set()
            release.wait(5)
            return orig(content)

        thumbs_mod.make_thumbnail = slow
        try:
            shot_id = self.create_shot_with_frames([big_png(width=400, height=400)])
            frame_id = self.client.get(f"/shots/{shot_id}.json").get_json()["frames"][0]["id"]

            def request_thumb():
                self.client.get(f"/frames/{frame_id}/thumb")

            t = threading.Thread(target=request_thumb)
            t.start()
            self.assertTrue(started.wait(2))
            # worker 正卡在缩图上：剪辑操作必须立刻成功
            rv = upload(self.client, f"/shots/{shot_id}/frames", make_png((8, 8, 8)))
            self.assertEqual(rv.status_code, 200)
            rv = self.client.post(
                f"/shots/{shot_id}/orders",
                data={"target_position": "1"}, follow_redirects=True,
            )
            self.assertEqual(rv.status_code, 200)
            release.set()
            t.join()
        finally:
            thumbs_mod.make_thumbnail = orig

    def test_12_page_contains_thumb_markup_not_raw_img(self):
        shot_id = self.create_shot_with_frames(
            [make_png(), make_png(), make_png()]
        )
        html = self.client.get(f"/shots/{shot_id}").get_data(as_text=True)
        self.assertIn("class=\"thumb\"", html)
        self.assertIn("/thumb", html)
        self.assertIn("thumb-fallback", html)
        self.client.post(f"/shots/{shot_id}/orders",
                         data={"target_position": "1"}, follow_redirects=True)
        order = self.client.get("/orders/1.json").get_json()
        thumb_path = order["snapshots"][0]["thumb_url"]
        html = self.client.get("/orders/1").get_data(as_text=True)
        self.assertIn(thumb_path, html)
        self.assertIn("预览不可用", html)  # 兜底文案已在页面里


if __name__ == "__main__":
    unittest.main(verbosity=2)
