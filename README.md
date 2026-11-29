# 定格动画补拍台（Flask + SQLite）

定格动画剪辑/补拍协作小站。剪辑员维护镜头帧条（上传 PNG、插帧、删帧、调序），
摄影师基于中间帧开补拍单并交回新图；系统按开单时冻结的三张原图自动核对，
通过才替换目标帧，否则新图留单复看、帧条不动。

## 业务规则与实现对照

| 规则 | 实现 |
| --- | --- |
| 一个镜头最多 24 帧 | 上传/插帧在事务内计数，超限拒绝（`app/shots.py` `add_frame`） |
| 单张图片限 2 MiB、仅 PNG | `MAX_CONTENT_LENGTH=3MiB` 硬拦截（413 页）+ `validate_png` 校验签名/IHDR/IEND 与 2 MiB 业务上限 |
| 开单选中间帧，冻结该帧与前后紧邻两帧原图 | `orders.open_order` 把三帧 **BLOB 复制** 进 `order_snapshot`，与帧条后续改动完全解耦；首尾帧不可开单 |
| 交回时三帧仍按原次序相邻、仍是开单三张原图才替换 | `orders.submit` 在 `BEGIN IMMEDIATE` 事务内按开单 `frame_id` 找三帧，校验存在性、position 连续、sha256 一致 |
| 镜头别处改动不影响替换 | 判定只认三帧自身的 id 相邻关系与内容，不依赖固定位置；末尾插帧、删头帧、整体调序均仍可通过 |
| 对不上：新图留单复看，帧条照旧 | mismatch 分支只更新单据（含新图 BLOB），不写 `frame` 表 |
| 交件结果与帧条替换一起生效 | 两者在同一个 `BEGIN IMMEDIATE` 事务内提交，不可能出现半生效 |
| 每单只收第一张有效 PNG，重送照报原结果 | 单据状态离开 `open` 后任何交件直接回原结论（JSON 带 `replayed: true`）；无效文件不消费单据 |
| 传图期间照常剪辑 | 网页操作互不阻塞；所有写操作走短事务 + SQLite WAL + `busy_timeout=5000` |
| 重启后可核对原图、新图、结论 | 图片全部以 BLOB 存 SQLite（命名卷 `/data`），无外部文件依赖 |
| 帧条/补拍单预览用等比缩略图 | `app/thumbnails.py`：长边最多 320px、小图不放大；后台单线程生成，请求端点 202 轮询 / 200 取图 / 503 预览不可用 |
| 同一份 PNG 只缩一次、两页共用 | 缓存键为内容 sha256；同哈希并发请求合并为一个后台任务；镜头页与补拍单命中同一份缓存字节 |
| 缩略图缓存上限 4 MiB | 进程内线程安全 LRU（`THUMBNAIL_CACHE_BYTES` 可配），超容量按最久未用淘汰，淘汰后再次请求自动重新生成 |
| 历史库 PNG 无需迁移 | 首次请求时懒生成；缩图在后台线程独立连接里进行，不占请求线程、不开写事务，缩图期间剪辑/交件照常 |
| 交件换图后缩略图自动换新、旧图盖不回 | 端点按当前行的 sha256 寻址；替换即换哈希，旧哈希的迟到响应无法命中新帧 |
| 补拍单参照图以留档为准 | 快照缩略图取自 `order_snapshot` BLOB，帧条后续替换不影响留档预览 |
| 缩图失败不影响原图 | 坏图端点回 503「预览不可用」，前端展示兜底文案；`/raw` 原图端点始终可打开 |

并发模型：gunicorn 单 worker + 8 线程；SQLite `BEGIN IMMEDIATE` 把写事务串行化，
20 个并发交件实测仅 1 个定论、其余 19 个幂等回报。缩略图由独立的 daemon worker
线程串行生成，与请求线程互不阻塞。

## 目录结构

```
app/
  __init__.py      应用工厂、限制常量、413 处理、缩略图服务注入
  db.py            SQLite 连接、建表、WAL、立即事务上下文
  images.py        PNG 校验与 sha256
  thumbnails.py    等比缩略图：后台 worker、sha256 去重任务、4 MiB LRU、三个 thumb 端点
  shots.py         帧条蓝图（镜头/帧 CRUD、调序、取图、JSON）
  orders.py        补拍单蓝图（开单、交件判定、留档取图、JSON）
  templates/       base/index/shot/order/error 五个页面（3 秒轮询自动刷新）
  static/style.css, static/thumbs.js（202 轮询 + 503 兜底）
tests/test_app.py        22 个 unittest 端到端用例
tests/test_thumbnails.py 15 个缩略图专项用例（缩放/去重/淘汰/失败/换图/历史库/不阻塞）
scripts/live_walkthrough.py  对真实 HTTP 服务的两窗口冲突走查（含缩略图场景，仅用标准库）
scripts/two_window_check.py 两窗口换图前后帧条与留档缩略图核对
scripts/failure_check.py     坏图 503「预览不可用」与原图可开核对
scripts/capacity_check.py    4 MiB 缓存上限与淘汰重生核对
wsgi.py            gunicorn 入口
Dockerfile / docker-compose.yml / entrypoint.sh
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

数据库在命名卷 `reshoot-data`（容器内 `/data/reshot.db`），`docker compose down`
不会删数据；`docker compose down -v` 才会清空。生产环境请改 `docker-compose.yml`
里的 `SECRET_KEY`。

## 本地不使用 Docker 运行

```bash
python3 -m virtualenv .venv
.venv/bin/pip install -r requirements.txt
RESHOOT_DB=./data/reshot.db .venv/bin/gunicorn \
  --bind 127.0.0.1:8000 --workers 1 --threads 8 wsgi:app
# 开发调试也可用：.venv/bin/flask --app app run --debug
```

## 测试与走查

```bash
# 1) 单元/端到端测试（Flask 测试客户端，临时库，共 37 项）
.venv/bin/python -m unittest discover -s tests -v

# 2) 两窗口冲突走查（先起好网站；含缩略图场景）
.venv/bin/python -I scripts/live_walkthrough.py http://127.0.0.1:8000

# 3) 缩略图专项自测（两窗口换图 / 坏图兜底 / 4MiB 容量）
.venv/bin/python scripts/two_window_check.py http://127.0.0.1:8000
.venv/bin/python scripts/failure_check.py http://127.0.0.1:8000
.venv/bin/python scripts/capacity_check.py http://127.0.0.1:8000
```

走查覆盖：开单留档 → 上传期间插帧/删帧/调序 → 交件通过并替换 → 重送幂等 →
三帧中插帧导致 mismatch 且帧条不动 → 调序拆散三帧 mismatch → 无效文件不消费单据 →
缩略图等比 320、同源共用、小图不放大、换图不回盖、留档为准。

## 主要 HTTP 接口

- `POST /shots` 建镜头；`GET /shots/<id>` 剪辑台；`GET /shots/<id>.json` 轮询数据
- `POST /shots/<id>/frames`（multipart，可选 `position` 插入，缺省追加）
- `POST /frames/<id>/delete`；`POST /shots/<id>/reorder`（重复字段 `order`）
- `POST /shots/<id>/orders`（`target_position`）开单
- `GET /orders/<id>` 单据页；`GET /orders/<id>.json` 单据数据
- `POST /orders/<id>/submit`（multipart；`Accept: application/json` 时返回 JSON 判定）
- `GET /frames/<id>/raw`、`/snapshots/<id>/raw`、`/orders/<id>/new-raw` 取原图
- `GET /frames/<id>/thumb`、`/snapshots/<id>/thumb`、`/orders/<id>/new-thumb`
  取等比缩略图：202=后台生成中（按 `Retry-After` 轮询）、200=PNG 缩略图、
  503=该图预览不可用（原图 raw 仍可打开）；缩略图以内容 sha256 寻址并缓存

## 待办 / 已知边界

- 本沙箱无 Docker 守护进程，Compose 文件只做了人工/YAML 核对，未实际
  `docker compose up`；已用与 `entrypoint.sh` 完全相同的 gunicorn 参数
  （单 worker + 8 线程）本地起服务跑通全部走查与自测，需在有 Docker 的环境再验收一次。
- 缩略图缓存是进程内内存（gunicorn 单 worker 下天然全局共享）；多 worker 部署时
  各进程各自缓存、去重范围限于本进程，容量按进程分别计 4 MiB。
- 无账号/权限体系，剪辑员与摄影师共享同一界面（按角色分工而非登录隔离）。
- 图片 BLOB 入库，超大流量场景可换对象存储；当前 24 帧 × 2 MiB 的体量下 SQLite 足够。
- 没有删除镜头/补拍单的界面（外键按 RESTRICT 防护误删）。
