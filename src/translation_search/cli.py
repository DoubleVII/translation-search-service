import argparse
import asyncio
from pathlib import Path

import uvicorn

from .cache import Cache
from .config import Settings


async def maintenance(args, settings):
    cache = Cache(settings.cache_path, settings.upstream_url, settings.cache_ttl)
    await cache.open()
    try:
        if args.command == "import-cache":
            print(f"Imported {await cache.import_jsonl(args.path)} rows")
        else:
            print(f"Pruned {await cache.prune()} expired rows")
    finally:
        await cache.close()


def main():
    parser = argparse.ArgumentParser(description="Translation search middleware")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
    commands.add_parser("prune-cache")
    importer = commands.add_parser("import-cache")
    importer.add_argument("path", type=Path)
    args = parser.parse_args()
    settings = Settings()
    if args.command == "serve":
        uvicorn.run(
            "translation_search.app:create_app",
            factory=True,
            host=settings.host,
            port=settings.port,
            workers=1,
            limit_concurrency=settings.max_pending * 2,
            timeout_graceful_shutdown=15,
        )
    else:
        asyncio.run(maintenance(args, settings))


if __name__ == "__main__":
    main()
