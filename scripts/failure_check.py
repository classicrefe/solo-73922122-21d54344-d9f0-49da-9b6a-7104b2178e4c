"""在运行中的库注入一张无法解码的 PNG，验证 503 预览不可用 + 原图可开。"""
import hashlib
import os
import sqlite3
import sys
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8003"
DB = os.environ.get("RESHOOT_DB", "/workspace/data/twowin.db")
PNG_SIG = b"\x89PNG\r\n\x1a\n"

conn = sqlite3.connect(DB)
shot_id = conn.execute("SELECT id FROM shot ORDER BY id LIMIT 1").fetchone()[0]
broken = PNG_SIG + b"\x00" * 64
digest = hashlib.sha256(broken).hexdigest()
pos = conn.execute("SELECT COALESCE(MAX(position)+1,0) FROM frame WHERE shot_id=?",
                   (shot_id,)).fetchone()[0]
cur = conn.execute(
    "INSERT INTO frame(shot_id, position, content, sha256) VALUES(?,?,?,?)",
    (shot_id, pos, broken, digest),
)
frame_id = cur.lastrowid
conn.commit()
conn.close()


def get(path):
    try:
        return urllib.request.urlopen(BASE + path)
    except urllib.error.HTTPError as e:
        return e


# 轮询直到非 202
status = None
for _ in range(50):
    r = get(f"/frames/{frame_id}/thumb")
    status = r.status
    if status != 202:
        break
    time.sleep(0.2)
print("thumb status:", status)
assert status == 503, f"期望 503，实际 {status}"
body = r.read().decode()
print("body:", body)
import json
assert "预览不可用" in json.loads(body)["error"]

raw = get(f"/frames/{frame_id}/raw")
print("raw status:", raw.status, "bytes match:", raw.read() == broken)
assert raw.status == 200
print("失败路径验证通过 ✅")
