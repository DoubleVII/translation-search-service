# 验证记录

日期：2026-11-21。Python 3.12.13，uv 0.10.8，Linux，本地单进程。

- `uv sync --locked`：通过，已创建 `.venv`。
- `.venv/bin/python -m pytest -q`：22 passed。
- `ruff check .`、`ruff format --check .`：通过。
- `uv build`：生成 wheel 与 source distribution。
- `uv sync --locked --no-dev` 后导入服务模块：通过；之后已恢复开发依赖。
- `docker compose config --quiet`：通过。未构建或启动 Docker 镜像。
- 原 pilot 缓存导入：处理 2,443 行，按请求键去重后为 2,442 条数据库记录；旧请求键校验通过。
- 原 pilot 泄漏语料：16326 条记录，复制到本地 `data/leakage_corpus.json`。
- 通过 HTTP ASGI 接口回放真实旧缓存：命中缓存，返回 5 条原始结果，无新增上游调用。

缓存、语料和本机 `.env` 均被 Git 忽略。已生成本机 `.env` 并启用语料过滤，其中 API 密钥留空；不会自动复制 GRRM 中的密钥。运行时无需访问 GRRM。

## HTTP 吞吐验证

```bash
uv run --locked python scripts/benchmark.py \
  --corpus data/leakage_corpus.json --output docs/benchmark.json
```

使用真实本地 HTTP 连接，模拟上游每次延迟 200 ms，服务启用完整原实验泄漏语料，输入速率为 20 条查询/秒。结果见 [benchmark.json](benchmark.json)。

| 情况 | 查询数 | 错误数 | 完成 QPS | P95 延迟 | 上游请求数 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 冷缓存 | 200 | 0 | 19.22 | 435.03 ms | 200 |
| 热缓存 | 200 | 0 | 20.01 | 44.28 ms | 0 |
| 相同查询同时发起 | 64 | 0 | 162.40 | 367.00 ms | 1 |

冷缓存统计包含最后一批请求等待上游的排空时间。该短时测试验证中间层的目标规模，不代表长期负载或真实 DeepSeek 的服务水平。未使用真实 API 进行吞吐压测，未验证实际账号额度与真实网络错误。

## 可用性改进验证（2026-11-23）

- 使用 `.venv/bin/python -m pytest -q -k 'not blank_optional_env_values'`：43 项通过。保留但未运行原有 dotenv 读取测试，整个验证未读取项目 `.env`。
- 新增故障测试覆盖主密钥 401/402/403 切换、双密钥失效、并发只切换一次、缺失主密钥、429 不切换、在线切回 main、热配置和统计重启恢复、配置落盘失败不应用、存储故障仍能自动切换、旧请求不会熔断新配置、热更新重试预算、熔断/单探针恢复、过期缓存宽限及重新过滤、缓存损坏/读写故障/慢写、缓存和统计存储启动失败、独立管理员鉴权及密钥脱敏。
- Firefox headless 真实浏览器验证登录、统计卡片、在线保存 QPS、峰值曲线、退出清空数据；390 px 移动视口无横向溢出。浏览器与 API 测试仅使用临时目录和假密钥。
- 本地真实 HTTP 压测：20 条冷查询、20 条热查询、64 条相同并发查询，共 104 请求零错误；上游分别调用 20、0、1 次。此小规模验证不代表真实供应商容量。
- Ruff 检查、格式检查及 `uv build --offline` 通过；wheel 含完整 dashboard 静态资源，源码归档不包含运行日志和 `.env`。
