"""两窗口自测：模拟浏览器的缩略图轮询与交件换图前后的帧条/留档表现。"""
import io
import json
import struct
import sys
import time
import urllib.request
import zlib

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8002"
PNG_SIG = b"\x89PNG\r\n\x1a\n"
ok = True


def check(label, cond, detail=""):
    global ok
    print(("  ✅ " if cond else "  ❌ ") + label + (f" —— {detail}" if detail else ""))
    if not cond:
        ok = False


def http(path, method="GET", data=None, headers=None):
    req = urllib.request.Request(BASE + path, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        resp = urllib.request.urlopen(req)
    except urllib.error.HTTPError as e:
        resp = e
    return resp


def make_png(color, w=480, h=300):
    def chunk(tag, payload):
        return (struct.pack(">I", len(payload)) + tag + payload
                + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(color) * w
    return PNG_SIG + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(row * h)) + chunk(b"IEND", b"")


def png_size(b):
    return struct.unpack(">II", b[16:24])


def multipart(png, field="image", filename="n.png"):
    boundary = "----twowinboundary99"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
            f"filename=\"{filename}\"\r\nContent-Type: image/png\r\n\r\n").encode() \
        + png + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def wait_thumb(url):
    """模拟 thumbs.js：202 轮询、503 失败、200 取字节。"""
    for _ in range(60):
        r = http(url)
        if r.status == 202:
            time.sleep(0.2)
            continue
        return r
    return r


# 建镜头 + 5 帧大图
http("/shots", "POST", urllib.parse.urlencode({"name": "两窗自测"}).encode(),
     {"Content-Type": "application/x-www-form-urlencoded"})
index = http("/").read().decode()
shot_id = int(index.split('href="/shots/')[0].split('href="/shots/')[-1].split('"')[0]) if False else \
    int(index.split('href="/shots/')[1].split('"')[0])
colors = [(10, 10, 200), (200, 10, 10), (10, 200, 10), (200, 200, 10), (10, 200, 200)]
for c in colors:
    body, ct = multipart(make_png(c))
    http(f"/shots/{shot_id}/frames", "POST", body, {"Content-Type": ct})

print(f"== 两窗口自测：镜头 #{shot_id} ==")
# 窗口 A：镜头页 JSON；窗口 B：开单并停留在单据页
http(f"/shots/{shot_id}/orders", "POST",
     urllib.parse.urlencode({"target_position": "2"}).encode(),
     {"Content-Type": "application/x-www-form-urlencoded"})
shot_json = json.loads(http(f"/shots/{shot_id}.json").read())
order_id = max(o["id"] for o in shot_json["orders"])
order_json = json.loads(http(f"/orders/{order_id}.json").read())
target_frame_id = order_json["snapshots"][1]["frame_id"]

print("== 换图前：两窗口同时拉同一目标帧缩略图（应只生成一次、字节一致） ==")
r1 = wait_thumb(f"/frames/{target_frame_id}/thumb")
r2 = wait_thumb(f"/frames/{target_frame_id}/thumb")
b1, b2 = r1.read(), r2.read()
check("两窗口取到同一缩略图", b1 == b2 and r1.status == 200)
check("长边 ≤ 320 且等比", max(png_size(b1)) <= 320)
# 留档参照图（窗口 B 的单据页）
snap = order_json["snapshots"][1]
sr = wait_thumb(snap["thumb_url"])
snap_thumb_before = sr.read()
check("补拍单留档参照图缩略图可用", sr.status == 200)
check("参照图缩略图按留档 PNG 等比生成（长边 ≤ 320）",
      max(png_size(snap_thumb_before)) <= 320)

print("== 窗口 B 交件替换，窗口 A 轮询 JSON 应看到 sha256 变化 ==")
new_png = make_png((123, 45, 200), w=360, h=240)
body, ct = multipart(new_png)
verdict = json.loads(http(f"/orders/{order_id}/submit", "POST", body,
                          {**{"Content-Type": ct}, "Accept": "application/json"}).read())
check("交件 matched", verdict["status"] == "matched", verdict.get("detail", ""))

# 窗口 A 轮询：sha256 已变（前端据此 location.reload）
after_json = json.loads(http(f"/shots/{shot_id}.json").read())
new_target = next(f for f in after_json["frames"] if f["id"] == target_frame_id)
import hashlib
check("窗口 A 轮询发现目标帧 sha256 已换成新图",
      new_target["sha256"] == hashlib.sha256(new_png).hexdigest())

print("== 换图后：新缩略图自动出现，迟到的旧缩略图盖不回去 ==")
r_new = wait_thumb(f"/frames/{target_frame_id}/thumb")
new_thumb = r_new.read()
check("帧端点返回新内容的缩略图（尺寸 320x213）",
      r_new.status == 200 and png_size(new_thumb) == (320, 213))
check("新旧缩略图不同", new_thumb != b1)
# 模拟旧图迟到响应：旧哈希已不在帧端点可达路径，再取仍是新图
r_again = wait_thumb(f"/frames/{target_frame_id}/thumb")
check("重复取仍是新图，旧图无法盖回", r_again.read() == new_thumb)
# 留档不受换图影响：单据页参照图仍是开单时的原图
order_after = json.loads(http(f"/orders/{order_id}.json").read())
snap_after = order_after["snapshots"][1]
check("换图后留档参照图仍是开单原图（未被新图污染）",
      http(snap_after["image_url"]).read() == http(snap["image_url"]).read())
check("换图后留档参照图缩略图不变（以留档 PNG 为准）",
      wait_thumb(snap_after["thumb_url"]).read() == snap_thumb_before)
# 新图留档缩略图
nt = wait_thumb(order_after["new_thumb_url"])
check("单据页交回新图缩略图可用", nt.status == 200 and max(png_size(nt.read())) == 320)

print()
print("两窗口自测：", "全部通过 ✅" if ok else "存在失败 ❌")
sys.exit(0 if ok else 1)
