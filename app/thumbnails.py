"""等比缩略图服务：后台单线程生成 + 进程内 LRU 缓存。

设计要点（对照需求）：
- 等比缩略图，长边最多 THUMBNAIL_MAX_EDGE（320）像素；原图更小时不放大。
- 缓存键是图片内容的 sha256：镜头页与补拍单遇到同一份 PNG 共用同一份缩略图；
  交件替换后帧条指向新内容的新哈希，迟到的旧图缩略图不可能盖回新图。
- 同一时刻每个哈希只生成一次：并发窗口的请求合并到同一个后台任务，只缩一次。
- 后台线程在 Flask 应用上下文里自行开 SQLite 连接读图，不占用请求线程，
  也不持有写事务，缩图期间其他窗口的剪辑/交件短事务照常提交（互不阻塞）。
- 缓存字节总量有上限（默认 4 MiB），按 LRU 淘汰；淘汰后再次请求会重新生成。
- 已在数据库里的历史 PNG 不需要迁移，首次请求时懒生成即可。
- 生成失败（图片损坏、解码失败等）只影响该图的预览：端点返回 503，
  页面提示“预览不可用”，原图 raw 端点始终不受影响、仍可打开。
"""
import io
import queue
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from enum import Enum

from flask import current_app

from .db import get_db

THUMBNAIL_MAX_EDGE = 320
THUMBNAIL_CACHE_BYTES = 4 * 1024 * 1024
# 失败任务的重试冷却：冷却期内直接回 503，避免坏图被无限排队
FAILED_RETRY_INTERVAL = 30.0
PNG_MIMETYPE = "image/png"


class JobState(str, Enum):
    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"


@dataclass
class _Job:
    # source 是 (kind, source_id)，由具体蓝图解析为 BLOB；
    # kind ∈ {"frame", "snapshot", "new_image"}
    sources: set
    event: threading.Event
    state: JobState = JobState.PENDING
    data: bytes | None = None
    finished_at: float | None = None


class _ThumbnailCache:
    """线程安全的 LRU 字节缓存，总字节数不超过 capacity。"""

    def __init__(self, capacity):
        self.capacity = capacity
        self._lock = threading.Lock()
        # OrderedDict 按插入/访问顺序保留，move_to_end 即标记为最近使用
        self._items: "OrderedDict[str, bytes]" = OrderedDict()
        self.total_bytes = 0

    def get(self, digest):
        with self._lock:
            data = self._items.get(digest)
            if data is not None:
                self._items.move_to_end(digest)
            return data

    def put(self, digest, data):
        size = len(data)
        # 单张缩略图就超过总上限：不缓存（每次请求重新生成），避免抖动淘汰
        if size > self.capacity:
            return
        with self._lock:
            old = self._items.pop(digest, None)
            if old is not None:
                self.total_bytes -= len(old)
            self._items[digest] = data
            self.total_bytes += size
            while self.total_bytes > self.capacity and self._items:
                _oldest_digest, oldest = next(iter(self._items.items()))
                self._items.popitem(last=False)
                self.total_bytes -= len(oldest)

    def drop(self, digest):
        with self._lock:
            old = self._items.pop(digest, None)
            if old is not None:
                self.total_bytes -= len(old)

    def __contains__(self, digest):
        with self._lock:
            return digest in self._items


class ThumbnailService:
    """单 worker 后台生成 + 去重任务表 + LRU 缓存。"""

    def __init__(self, app, capacity=THUMBNAIL_CACHE_BYTES):
        self._app = app
        self._cache = _ThumbnailCache(capacity)
        self._jobs: dict[str, _Job] = {}
        self._lock = threading.Lock()
        self._queue: queue.Queue[str] = queue.Queue()
        self._worker = threading.Thread(
            target=self._run, name="thumbnail-worker", daemon=True
        )
        self._worker.start()

    # ---------- 请求侧 ----------

    def request(self, digest, source):
        """返回 (state, data)；首次见到的哈希会入队后台生成。

        source = (kind, source_id)，用于后台线程回库取 BLOB。
        同一哈希的并发请求只入队一次，共享同一个任务事件。
        """
        cached = self._cache.get(digest)
        if cached is not None:
            return JobState.READY, cached

        with self._lock:
            job = self._jobs.get(digest)
            if job is None:
                job = _Job(sources={source}, event=threading.Event())
                self._jobs[digest] = job
                queued = True
            elif job.state == JobState.PENDING:
                # 已有进行中的任务：合并来源，共享事件，只缩一次
                job.sources.add(source)
                queued = False
            elif job.state == JobState.READY and job.data is not None:
                # 理论上缓存命中会提前返回；兜底直接给结果
                return JobState.READY, job.data
            else:
                # 失败任务：冷却期内回 503，过了冷却才重新入队再试一次
                if job.finished_at and time.monotonic() - job.finished_at < FAILED_RETRY_INTERVAL:
                    return JobState.FAILED, None
                job.state = JobState.PENDING
                job.event = threading.Event()
                job.finished_at = None
                job.sources.add(source)
                queued = True
        if queued:
            self._queue.put(digest)
        return JobState.PENDING, None

    def wait(self, digest, timeout=None):
        """阻塞等待某个任务（测试用），返回 (state, data)。"""
        with self._lock:
            job = self._jobs.get(digest)
            if job is None:
                cached = self._cache.get(digest)
                if cached is not None:
                    return JobState.READY, cached
                return JobState.FAILED, None
        job.event.wait(timeout)
        cached = self._cache.get(digest)
        if cached is not None:
            return JobState.READY, cached
        return job.state, job.data

    def cache_info(self):
        with self._cache._lock:
            return {
                "capacity": self._cache.capacity,
                "total_bytes": self._cache.total_bytes,
                "entries": len(self._cache._items),
            }

    # ---------- worker 侧 ----------

    def _run(self):
        while True:
            digest = self._queue.get()
            try:
                self._process(digest)
            except Exception:  # 后台线程绝不能因单张图异常而退出
                self._app.logger.exception("缩略图后台任务异常 sha=%s", digest)
                self._mark_failed(digest)
            finally:
                self._queue.task_done()

    def _process(self, digest):
        if digest in self._cache:
            self._finish_ready(digest, self._cache.get(digest))
            return
        with self._lock:
            job = self._jobs.get(digest)
            if job is None or job.state != JobState.PENDING:
                # 任务已完成/已失败或被移除：本轮无需处理
                return
            sources = list(job.sources)

        content = None
        # 依次尝试登记过的来源（帧可能已被替换/删除，快照与新图最稳定）
        for kind, source_id in sources:
            content = self._load_content(kind, source_id, digest)
            if content is not None:
                break
        if content is None:
            self._mark_failed(digest)
            return

        try:
            # 经模块属性查找，便于测试注入慢函数/失败函数
            data = sys.modules[__name__].make_thumbnail(content)
        except Exception:
            self._app.logger.exception("缩略图生成失败 sha=%s", digest)
            self._mark_failed(digest)
            return

        self._cache.put(digest, data)
        self._finish_ready(digest, data)

    def _load_content(self, kind, source_id, digest):
        """在独立应用上下文里开新连接读图，绝不碰请求线程的连接/事务。

        每次任务新建连接：SQLite WAL 下长连接可能停留在旧快照，
        看不到请求线程刚刚提交（上传/交件）的 BLOB。
        """
        import sqlite3

        with self._app.app_context():
            db_path = current_app.config["DB_PATH"]
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            try:
                if kind == "frame":
                    row = conn.execute(
                        "SELECT content FROM frame WHERE id=?", (source_id,)
                    ).fetchone()
                elif kind == "snapshot":
                    row = conn.execute(
                        "SELECT content FROM order_snapshot WHERE id=?", (source_id,)
                    ).fetchone()
                elif kind == "new_image":
                    row = conn.execute(
                        "SELECT new_content AS content FROM reshoot_order WHERE id=?",
                        (source_id,),
                    ).fetchone()
                else:
                    return None
                if row is None or row["content"] is None:
                    return None
                # 防御：只信任与请求哈希一致的内容，防止来源被改写后缩错图
                from .images import sha256_hex

                data = row["content"]
                return data if sha256_hex(data) == digest else None
            finally:
                conn.close()

    def _finish_ready(self, digest, data):
        with self._lock:
            job = self._jobs.get(digest)
            if job is not None:
                job.state = JobState.READY
                job.data = data
                job.finished_at = time.monotonic()
                job.event.set()
                # 成功的任务留不留表无所谓，缓存已是事实来源；清掉省内存
                self._jobs.pop(digest, None)

    def _mark_failed(self, digest):
        with self._lock:
            job = self._jobs.get(digest)
            if job is not None:
                job.state = JobState.FAILED
                job.finished_at = time.monotonic()
                job.event.set()
                # 保留失败任务：冷却期内请求直接回 503，不再反复入队


def make_thumbnail(content, max_edge=THUMBNAIL_MAX_EDGE):
    """把 PNG 字节缩成等比 PNG 缩略图字节；长边不超过 max_edge，小图不放大。"""
    from PIL import Image

    with Image.open(io.BytesIO(content)) as im:
        im.load()
        width, height = im.size
        if max(width, height) <= max_edge:
            # 已经够小：不放大，原样返回（仍是同一份 PNG 字节的副本语义）
            return bytes(content)
        if im.mode not in ("RGB", "RGBA", "L", "LA", "P"):
            im = im.convert("RGBA")
        im = im.copy()
    try:
        im.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        # 不用 optimize=True：它会尝试多种 zlib 策略，同内容也可能产出不同字节，
        # 破坏“同一 PNG 缩略图完全一致”的内容寻址预期
        im.save(out, format="PNG", compress_level=6)
        return out.getvalue()
    finally:
        im.close()


def get_service():
    """取当前应用绑定的单例服务（由应用工厂注入）。"""
    return current_app.extensions["thumbnail_service"]


# ---------- HTTP 蓝图：三种来源共用同一套缓存与任务去重 ----------

from flask import Blueprint  # noqa: E402
from flask import abort  # noqa: E402
from flask import jsonify  # noqa: E402

bp = Blueprint("thumbs", __name__)

# kind -> (取哈希与存在性的 SQL, source_id 参数名)
_SOURCE_SQL = {
    "frame": ("SELECT sha256 FROM frame WHERE id=?", "frame_id"),
    "snapshot": ("SELECT sha256 FROM order_snapshot WHERE id=?", "snapshot_id"),
    "new_image": (
        "SELECT new_sha256 AS sha256 FROM reshoot_order WHERE id=?",
        "order_id",
    ),
}


def _thumb_response(kind, source_id):
    sql, _ = _SOURCE_SQL[kind]
    row = get_db().execute(sql, (source_id,)).fetchone()
    if row is None or row["sha256"] is None:
        abort(404)
    digest = row["sha256"]
    state, data = get_service().request(digest, (kind, source_id))
    if state is JobState.READY:
        return current_app.response_class(
            data,
            mimetype=PNG_MIMETYPE,
            headers={"Cache-Control": "no-store"},
        )
    if state is JobState.FAILED:
        # 预览不可用：原图 raw 端点不受影响，仍可打开
        return (
            jsonify(error="预览不可用", sha256=digest),
            503,
            {"Retry-After": "5"},
        )
    # 后台缩图中：前端收到 202 后轮询等待，不阻塞页面其它操作
    return (
        jsonify(status="generating", sha256=digest),
        202,
        {"Retry-After": "1", "Cache-Control": "no-store"},
    )


@bp.route("/frames/<int:frame_id>/thumb")
def frame_thumb(frame_id):
    return _thumb_response("frame", frame_id)


@bp.route("/snapshots/<int:snapshot_id>/thumb")
def snapshot_thumb(snapshot_id):
    return _thumb_response("snapshot", snapshot_id)


@bp.route("/orders/<int:order_id>/new-thumb")
def new_image_thumb(order_id):
    return _thumb_response("new_image", order_id)
