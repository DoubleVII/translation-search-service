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
