"""Real HTTP load test against a delayed local fake DeepSeek; no external API calls."""

import argparse
import asyncio
import json
import math
import socket
import statistics
import tempfile
import time
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI

from translation_search.app import create_app
from translation_search.config import Settings


def listener():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(512)
    sock.setblocking(False)
    return sock


async def main(args):
    upstream = FastAPI()
    calls = 0

    @upstream.post("/v1/tools/search")
    async def fake_search(body: dict):
        nonlocal calls
        calls += 1
        await asyncio.sleep(args.upstream_delay)
        return {
            "results": [
                {
                    "title": "Dictionary",
                    "url": "https://example.org/definition",
                    "summary": "A simulated definition, " * 50,
                }
            ]
        }

    with tempfile.TemporaryDirectory() as directory:
        sockets = [listener(), listener()]
        urls = [f"http://127.0.0.1:{s.getsockname()[1]}" for s in sockets]
        settings = Settings(
            _env_file=None,
            cache_path=Path(directory) / "cache.sqlite3",
            deepseek_api_key="benchmark-fake-key",
            upstream_url=urls[0] + "/v1/tools/search",
            upstream_qps=args.qps,
            trust_env=False,
            service_api_key="",
            leakage_corpus=args.corpus,
        )
        apps = [upstream, create_app(settings)]
        servers = [
            uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False)) for app in apps
        ]
        tasks = [
            asyncio.create_task(server.serve(sockets=[sock]))
            for server, sock in zip(servers, sockets, strict=True)
        ]
        try:
            while not all(server.started for server in servers):
                if any(task.done() for task in tasks):
                    raise RuntimeError("Benchmark server failed to start")
                await asyncio.sleep(0.01)
            async with httpx.AsyncClient(
                base_url=urls[1],
                timeout=130,
                trust_env=False,
                limits=httpx.Limits(max_connections=256, max_keepalive_connections=128),
            ) as client:
                report = {
                    "requests_per_phase": args.requests,
                    "offered_qps": args.qps,
                    "upstream_delay_seconds": args.upstream_delay,
                    "corpus_filter_enabled": args.corpus is not None,
                    "phases": {},
                }
                for phase in ("cold", "warm", "coalesced"):
                    before, started = calls, time.monotonic()

                    async def one(index, phase=phase, started=started):
                        if phase != "coalesced":
                            await asyncio.sleep(
                                max(0, started + index / args.qps - time.monotonic())
                            )
                        start = time.monotonic()
                        query = (
                            "Shared burst meaning?" if phase == "coalesced" else f"Term {index}?"
                        )
                        response = await client.post("/v1/search", json={"query": query})
                        return response.status_code, time.monotonic() - start

                    count = 64 if phase == "coalesced" else args.requests
                    results = await asyncio.gather(*(one(i) for i in range(count)))
                    elapsed = time.monotonic() - started
                    latencies = sorted(r[1] for r in results)
                    report["phases"][phase] = {
                        "requests": count,
                        "errors": sum(r[0] != 200 for r in results),
                        "elapsed_seconds": round(elapsed, 3),
                        "completed_qps": round(count / elapsed, 2),
                        "upstream_calls": calls - before,
                        "latency_p50_ms": round(statistics.median(latencies) * 1000, 2),
                        "latency_p95_ms": round(latencies[math.ceil(count * 0.95) - 1] * 1000, 2),
                    }
                rendered = json.dumps(report, indent=2) + "\n"
                if args.output:
                    args.output.parent.mkdir(parents=True, exist_ok=True)
                    args.output.write_text(rendered)
                print(rendered)
                assert all(p["errors"] == 0 for p in report["phases"].values())
                assert report["phases"]["cold"]["upstream_calls"] == args.requests
                assert report["phases"]["warm"]["upstream_calls"] == 0
                assert report["phases"]["coalesced"]["upstream_calls"] == 1
        finally:
            for server in servers:
                server.should_exit = True
            await asyncio.gather(*tasks)
            for sock in sockets:
                sock.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--qps", type=float, default=20)
    parser.add_argument("--upstream-delay", type=float, default=0.2)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--corpus", type=Path)
    asyncio.run(main(parser.parse_args()))
