# Translation Search Service

从 GRRM 的 `scripts/search_postedit_pilot/middleware.py` 提取的独立 DeepSeek Search 中间层，用于翻译后编辑工具调用及 RL rollout。无需安装 GRRM，也不依赖翻译模型或评估模型。

提供异步 HTTP 服务、受限搜索参数、持久化原始响应缓存、测试集泄漏过滤、并发请求去重、上游限速和有限重试。新增 `/dashboard` 运行面板、持久化分钟统计、主备密钥自动切换、配置热更新、熔断与过期缓存降级。模型只需提供 `query`、`need_content`，批量接口另需 `span_id`；DeepSeek 密钥及其余参数由服务端管理。

## 使用 uv 启动

```bash
cd /home/yangs/repo/double7/translation-search-service
uv sync --locked
cp .env.example .env  # 已有配置时保留现有 .env
```

编辑 `.env`，设置 `TS_DEEPSEEK_API_KEY`。需要跨主机访问时设置 `TS_HOST=0.0.0.0` 和 `TS_SERVICE_API_KEY`，训练端携带 `Authorization: Bearer <TS_SERVICE_API_KEY>`。

```bash
uv run --locked translation-search serve
```

默认监听 `127.0.0.1:8080`；交互式接口说明在 `/docs`。开发环境为 `.venv/bin/python`，依赖版本记录于 `uv.lock`。

```bash
curl http://127.0.0.1:8080/v1/search \
  -H 'Content-Type: application/json' \
  -d '{"query":"What does ma frite mean in Swiss French at a swimming pool?","need_content":false}'
```

## 运行监控与在线配置

设置独立的 `TS_ADMIN_API_KEY` 后打开 `/dashboard` 登录。可查看访问量、峰值 QPS/并发、缓存命中率、7 天分钟曲线、主备账户余额、网络心跳和故障告警，并更新主备 API key、限速、超时、重试与降级参数。`TS_DEEPSEEK_BACKUP_API_KEY` 配置备用密钥；main 被上游以 401/402/403 拒绝后自动切换并告警，更新主密钥后可在面板切回 main。

热配置持久化后优先于同名启动配置。管理 API 使用独立管理员凭据，默认关闭；所有密钥均不回显。详细配置、指标口径、降级行为和存储恢复说明见 [可用性与运行面板](docs/availability.md)。

## API 与 RL 接入

告警可通过 Agent Mail CLI 发送邮件；设置 `TS_ALERT_EMAIL_TO` 后启用，安装、授权与启动方式见 [告警邮件](docs/mail-alerts.md)。

| 接口 | 用途 |
| --- | --- |
| `POST /v1/search` | 单次查询，返回 `results`、`filtered_count`、`meta` |
| `POST /v1/search/batch` | 并行查询多个 span，返回按输入顺序排列的 `results_by_span` |
| `GET /healthz` | 进程存活检查，无需鉴权 |
| `GET /readyz` | 本地降级状态、当前密钥是否配置、熔断与语料过滤状态 |
| `GET /dashboard` | 运行面板登录页，运行数据与写操作使用独立管理员鉴权 |
| `GET /admin/status`、`GET/PATCH /admin/config` | 统计、告警与配置热更新，需管理员鉴权 |
| `GET /metrics` | Prometheus 指标；启用服务密钥后需要鉴权 |

单次请求：

```json
{"span_id":0,"query":"What does Notching Toe Kicks mean in cabinet machining?","need_content":false}
```

批量请求：

```json
{"queries":[
  {"span_id":0,"query":"What does ma frite mean at a Swiss swimming pool?","need_content":false},
  {"span_id":1,"query":"What is a swimming noodle used for?","need_content":false}
]}
```

`query` 去除首尾空格后必须为 1–128 个 Unicode 字符；`need_content` 必须是布尔值，默认为 `false`。不接受额外参数或 `site:`、`lang:`、`after:`、`before:`、`ori_question:` 等操作符。服务鼓励自然语言问题，是否为真正的自然语言由提示词引导，不用正则判定语义。返回数量固定为服务配置的 5 条，模型不能修改。`span_id` 不参与搜索和缓存键。

`meta` 包含 `cache_key`、`cache_hit`、`coalesced`、固定上游请求体、当前调用的 `http_attempts`、被过滤链接及原因、`raw_count` 和耗时。`cache_hit` 专指数据库命中；并发等待同一查询用 `coalesced=true` 标识。合并的等待者不重复记录 HTTP 尝试次数，整体调用开销以 `/metrics` 的计数为准。

参数错误返回 422；鉴权失败返回 401；队列满或暂时性上游失败重试耗尽返回 503；总时限到期返回 504；不可重试的上游拒绝及错误响应格式返回 502，附 `error.code` 和可用时的 `upstream_status`，不会回传上游错误正文。批量请求先验证所有参数及 span ID；单个查询的上游失败作为该项的 `error` 返回，批量 HTTP 状态仍为 200，调用方需检查每项。

[examples/rl_tool.py](examples/rl_tool.py) 包含原生 tool schema、提示词建议以及异步调用封装：

```bash
uv run python examples/rl_tool.py
```

训练 worker 应复用 `httpx.AsyncClient` 连接池，HTTP 客户端超时应大于服务的 `TS_REQUEST_TIMEOUT`（示例为 130 秒）。受保护部署需在客户端设置鉴权头。

服务无 rollout 会话状态。**每条样本的搜索轮数、每轮查询数不超过 span 数、span 下标合法性，由训练控制器负责**。示例 `RolloutSearch` 支持设定 1 或 2 轮并在调用前检查预算；每轮收集成一个 batch，同一 span 每轮至多一条查询。HTTP 错误也消耗已发起的轮次，避免失败导致无限重试。服务端检查 batch 内 span ID 唯一，但不知道调用方实际有多少 span。

## 并发与故障处理

使用一个 Uvicorn 进程、共享 `httpx.AsyncClient` 和异步连接池。默认最多 64 个并行上游请求、256 个不同查询处于执行或排队状态。缓存未命中的相同查询共享一个任务，不同查询可同时执行；某个等待调用被取消不会取消其他等待者的搜索。

默认将所有上游 HTTP 尝试平滑限制为 20 QPS，重试也消耗限额。缓存命中不消耗上游额度。达到队列容量时快速返回 503，避免 RL 大批量请求无限堆积。成功返回空结果也会缓存；错误响应不会缓存。

HTTP 408、429、全部 5xx 及网络传输错误会重试，默认最多额外重试 3 次（总计 4 次尝试）。采用带随机抖动的指数退避，并遵守 `Retry-After` 秒数或 HTTP 日期；等待超过总时限时返回超时。其他 HTTP 4xx 不进行普通重试；401/402/403 可触发一次主备密钥切换。单次上游 HTTP 超时默认 30 秒，总查询时限默认 120 秒，包括排队、限速、重试及写缓存。

`TS_MAX_CONCURRENCY` 应至少覆盖「目标上游 QPS × 上游延迟秒数」，再预留余量。例如 20 QPS、2 秒延迟对应约 40 个在途请求。慢上游、重试和额度不足都会降低有效查询吞吐。20 QPS 指单条搜索查询；一个包含 5 个 span 的 batch 最多产生 5 次搜索。

**部署时保留单进程、单副本。** SQLite 支持多进程读取，但限速与请求合并状态仅在进程内；直接增加 workers/副本会使总 QPS 相乘且相同查询可能重复调用。当前目标规模使用 SQLite 即可；未来横向扩容需增加集中式限速、分布式查询锁及共享缓存（例如 Redis/PostgreSQL）。

## 缓存与泄漏过滤

使用 SQLite WAL，通过 `aiosqlite` 在后台线程处理数据库 I/O，HTTP 请求期间不持有数据库事务。缓存键与原 pilot 一致：完整固定请求体的 SHA256；数据库额外按上游 URL 分区。原始响应在截断、过滤之前存储；每次读取重新过滤，因此替换泄漏语料后无需清空原始缓存。默认有效期 7 天，`TS_CACHE_TTL=0` 表示永久保留，适合固定缓存复现实验。

```bash
uv run translation-search import-cache /path/to/search_cache.jsonl
uv run translation-search prune-cache
```

导入支持原 pilot 的 JSONL，校验请求键和响应格式，保留原条目时间；过期导入条目不会被命中。重复键覆盖已有条目；若某行失败则停止，此前导入的行保留，可以修复后重新执行。`prune-cache` 按启动配置删除已过期行，不会自动压缩数据库文件。服务运行时每 60 秒自动清理超出 TTL 与降级宽限的条目，保留可用于故障降级的缓存。迁移大型缓存时建议先停止服务。备份运行中的缓存请使用 SQLite backup 工具；停服后可复制数据库文件。

泄漏过滤沿用 pilot 的保守策略：

- URL（解码后）或标题包含 WMT、Seed-X、LTB 等已知评测集标记时，丢弃整条搜索结果。
- 对测试语料的 `src_text`、`ref_text`、`trg_text`、`candidate` 做 NFKC、大小写和字母数字归一化，建立长度 64、步长 16 的片段指纹；在完整搜索文本中扫描匹配，命中后丢弃整条结果。
- 完成检查后才截断给模型的 `snippet`/`summary`/`content`，上限分别为 1000/2400/7000 字符。

`TS_LEAKAGE_CORPUS` 接受 JSON 数组或 `.jsonl` 文件；启动时加载，更换后重启服务。未设置时仍进行已知 benchmark URL/标题过滤，但**不进行测试文本匹配**。本策略无法保证识别改写、翻译、少于 64 个归一化字符的句子或未知评测集，且可能误删包含相关标记的正常网页。搜索摘要及正文仍应作为不可信证据交给模型。

原实验语料保存在公共盘，数据库保留本机 `data/`。导入其他实验资源时：

```bash
mkdir -p /home/zfs01/yangs/data/translation-search-service-data/corpus
cp ../GRRM/scripts/search_postedit_pilot/leakage_corpus.json /home/zfs01/yangs/data/translation-search-service-data/corpus/
uv run translation-search import-cache ../GRRM/scripts/search_postedit_pilot/search_cache.jsonl
# TS_LEAKAGE_CORPUS 使用 .env.example 中的公共盘绝对路径
```

数据和密钥均不提交 Git，分发项目后需要另行提供泄漏语料。此仓库中不含测试集内容或真实搜索响应。

## 配置

所有配置使用 `TS_` 前缀，可来自环境变量或工作目录下的 `.env`；环境变量优先。

| 环境变量 | 默认值 | 含义 |
| --- | --- | --- |
| `TS_DEEPSEEK_API_KEY` | 空 | 主 DeepSeek 密钥；主备均为空时允许读缓存，未命中返回 503 |
| `TS_SERVICE_API_KEY` | 空 | 本服务 Bearer 密钥；为空时禁用鉴权 |
| `TS_HOST` / `TS_PORT` | `127.0.0.1` / `8080` | CLI 监听地址 |
| `TS_UPSTREAM_URL` | `https://api.deepseek.com/v1/tools/search` | 完整上游搜索 URL |
| `TS_TRUST_ENV` | `true` | 是否读取 HTTP(S) 代理环境变量；本地压测关闭代理 |
| `TS_UPSTREAM_QPS` | `20` | 每秒上游尝试数，含重试 |
| `TS_MAX_CONCURRENCY` | `64` | 最大并行上游请求数 |
| `TS_MAX_PENDING` | `256` | 执行中及排队的不同查询总量 |
| `TS_UPSTREAM_TIMEOUT` | `30` | 单次 HTTP 网络操作超时秒数 |
| `TS_REQUEST_TIMEOUT` | `120` | 一次缓存未命中任务的总时限秒数 |
| `TS_MAX_RETRIES` | `3` | 首次尝试以外的重试次数 |
| `TS_RETRY_BASE` / `TS_RETRY_MAX` | `0.5` / `30` | 退避基数/指数退避上限秒数；不截短 Retry-After |
| `TS_RESULT_COUNT` | `5` | 返回条数，服务级设置，范围 1–50 |
| `TS_MAX_BATCH` | `32` | 单个 batch 最大查询数，最大可设置 256 |
| `TS_CACHE_PATH` | `data/search.sqlite3` | SQLite 数据库文件 |
| `TS_CACHE_TTL` | `604800` | 缓存有效秒数；0 为不失效 |
| `TS_LEAKAGE_CORPUS` | 未设置 | 测试语料路径 |

`/readyz` 检查本地数据库并报告降级/熔断状态，不探测 DeepSeek，不产生计费请求；即使没有配置上游密钥也允许用于缓存回放，此时 `upstream_configured=false`。降级时仍返回 HTTP 200，详细故障通过 `status=degraded` 和管理面板告警查看。`/metrics` 提供查询结果类型、实际 HTTP 尝试数及状态、在途查询数、逻辑查询耗时直方图和泄漏过滤计数；标签中不含 query 或样本 ID。

## 数据目录与跨机器部署

公共盘根目录为 `/home/zfs01/yangs/data/translation-search-service-data`：`corpus/` 保存泄漏过滤语料，`logs/` 保存运行日志，`backups/` 保存已有迁移前数据库快照。**运行中的 SQLite 数据库仍位于每台机器的本地磁盘**：缓存为 `data/search.sqlite3`，配置与统计默认为同目录的 `search.ops.sqlite3`。公共盘为 NFS，不用于运行 WAL 数据库；参见 [SQLite WAL 文件系统要求](https://www.sqlite.org/wal.html)。

`.env.example` 已设置公共盘语料路径。当前工作目录中的 `data/leakage_corpus.json`、`logs` 和原有 `serve_261122.log` 通过符号链接指向公共盘，兼容已有启动配置；新机器不依赖这些链接，可直接使用示例中的绝对路径。实际 `.env` 不会自动更新。

将新服务的标准输出和错误日志保存到公共盘：

```bash
set -o pipefail
uv run --locked translation-search serve 2>&1 | tee -a /home/zfs01/yangs/data/translation-search-service-data/logs/serve_$(date +%Y%m%d_%H%M%S).log
```

应用本身没有 `TS_LOG_PATH` 配置，日志路径由启动命令决定。新机器须已挂载公共盘，且运行用户有对应目录的读写权限。

切换部署机器时，先停止旧机器上的服务，确认正常退出，再手动复制 `data/search.sqlite3` 与存在时的 `data/search.ops.sqlite3` 到新机器的本地 `data/`。正常关闭会完成 WAL 检查点；如果还有 `-wal`、`-shm` 文件，先确认没有进程占用并完成 SQLite 检查点，不要只复制主文件。operations 数据库包含热更新密钥，需保留私有权限。语料和日志继续使用公共盘，无需复制；确认旧服务停止后再启动新服务。

## Docker 部署

```bash
# 先配置 .env 中的密钥，及所需语料挂载
# compose.yaml 默认仅将端口发布到宿主机回环地址
docker compose up -d --build
docker compose logs -f search
```

容器以非 root 用户运行，缓存使用持久化 volume。需要语料过滤时，按 `compose.yaml` 中的注释挂载语料文件并设置容器内路径。跨主机访问时修改 ports 映射并设置服务密钥。Dockerfile 使用固定版本 uv，通过 `uv sync --locked --no-dev --no-editable` 安装锁定的生产依赖。

## 验证

```bash
uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .
uv build
uv run --locked python scripts/benchmark.py --output docs/benchmark.json
# 如已迁移原实验语料，可增加 --corpus /home/zfs01/yangs/data/translation-search-service-data/corpus/leakage_corpus.json
```

测试覆盖输入验证、完整正文泄漏检测、并发及相同请求合并、重启后缓存复用和重新过滤、429/5xx/网络错误重试、不可重试错误、超时清理、排队过载、等待者取消、HTTP 鉴权、批量部分失败、限速、缓存导入与过期清理。

压测脚本启动真实本地 HTTP 服务与延迟 200 ms 的模拟 DeepSeek，按 20 QPS 分别发送 200 条冷缓存、200 条热缓存请求，另测试 64 条相同查询的并发合并。结果见 [docs/benchmark.json](docs/benchmark.json)。本次记录启用了原实验泄漏语料，冷缓存完成吞吐约 19.22 QPS，热缓存约 20.01 QPS，全部请求成功；64 条相同并发查询只触发一次上游请求。该结果用于验证中间层吞吐和开销，不代表真实 DeepSeek 的吞吐承诺。测试和压测均不调用真实 API。

接口协议及错误处理依据 [DeepSeek 官方 Search 文档](https://api-docs.deepseek.com/zh-cn/guides/search/)。仅封装 Search；Fetch 不在本项目范围内。
