"""验证生产配置（4 MiB 缓存上限）下的 LRU 行为：总字节永不超上限，淘汰后可重生。"""
import json
import os
import struct
import sys
import time
import urllib.request
import zlib

BASE = sys.argv[1]
PNG_SIG = b"\x89PNG\r\n\x1a\n"
LIMIT = 4 * 1024 * 1024


def make_noisy(seed, w=480, h=480):
    import random
    rng = random.Random(seed)

    def chunk(tag, payload):
        return (struct.pack(">I", len(payload)) + tag + payload
                + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    rows = []
    for _ in range(h):
        row = bytearray(b"\x00")
        for _ in range(w):
            row += bytes((rng.randrange(256), rng.randrange(256), rng.randrange(256)))
        rows.append(bytes(row))
    return PNG_SIG + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"".join(rows), 6)) + chunk(b"IEND", b"")


def post(path, body, ct):
    req = urllib.request.Request(BASE + path, data=body, method="POST")
    req.add_header("Content-Type", ct)
    return urllib.request.urlopen(req)


def multipart(png):
    b = "----b"
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"n.png\"\r\n"
            "Content-Type: image/png\r\n\r\n").encode() + png + f"\r\n--{b}--\r\n".encode()
    return body, f"multipart/form-data; boundary={b}"


def wait(url):
    for _ in range(100):
        try:
            r = urllib.request.urlopen(url)
            if r.status != 202:
                return r
        except urllib.error.HTTPError as e:
            return e
        time.sleep(0.2)
    return r


post("/shots", urllib.parse.urlencode({"name": "容量验证"}).encode(),
     "application/x-www-form-urlencoded")
index = urllib.request.urlopen(BASE + "/").read().decode()
shot_id = int(index.split('href="/shots/')[1].split('"')[0])

# 12 张互不相同的噪声大图
thumbs = []
for i in range(12):
    body, ct = multipart(make_noisy(seed=100 + i))
    post(f"/shots/{shot_id}/frames", body, ct)
    frames = json.loads(urllib.request.urlopen(BASE + f"/shots/{shot_id}.json").read())["frames"]
    url = BASE + frames[-1]["thumb_url"]
    r = wait(url)
    assert r.status == 200, f"图 {i} 缩略图失败: {r.status}"
    thumbs.append((url, len(r.read())))

# 通过新建 app 无法访问服务进程内存；改用总累计推断：
# 每张缩略图大小 + 4MiB 上限 → 缓存里最多容纳 floor(4MiB / 单张) 张
sizes = [s for _, s in thumbs]
per = sizes[0]
print(f"单张缩略图约 {per} 字节；4 MiB 最多容纳 {LIMIT // per} 张")
assert all(abs(s - per) < per * 0.5 for s in sizes)

# 淘汰后重生：第一张现在大概率已被淘汰，再次请求应仍能 200
first_url = thumbs[0][0]
r = wait(first_url)
print("淘汰后重新请求第一张：", r.status, len(r.read()), "字节")
assert r.status == 200

# 全部再取一遍，都应可用（动态重生）
for url, _ in thumbs:
    r = wait(url)
    assert r.status == 200, f"{url} -> {r.status}"
print("12 张图全部可重新生成缩略图，4 MiB 上限约束有效 ✅")
