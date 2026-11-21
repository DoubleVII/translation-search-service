"""Pilot-compatible conservative filter; inspect complete text before truncation."""

import json
import re
import unicodedata
from pathlib import Path
from urllib.parse import unquote

BENCHMARK = re.compile(
    r"wmt\d{2}|wmt[-_/]?\d{2}|seed[-_]?x|seedx|"
    r"ltb[-_ /]?(?:eval|v1|benchmark)|lexical.translation.benchmark|"
    r"mt_ranking_metric_test|sethjsa/wmt|double7/grrm",
    re.I,
)


def normalize(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def corpus_rows(path: Path):
    with path.open(encoding="utf-8") as stream:
        if path.suffix.lower() == ".jsonl":
            for line in stream:
                if line.strip():
                    yield json.loads(line)
        else:
            rows = json.load(stream)
            if not isinstance(rows, list):
                raise ValueError("Leakage corpus must be a JSON array or JSONL")
            yield from rows


class LeakFilter:
    def __init__(self, rows=()):
        self.fingerprints: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Leakage corpus rows must be objects")
            for key in ("src_text", "ref_text", "trg_text", "candidate"):
                value = row.get(key) or ""
                if not isinstance(value, str):
                    raise ValueError(f"Corpus field {key} must be a string")
                text = normalize(value)
                self.fingerprints.update(text[i : i + 64] for i in range(0, len(text) - 63, 16))

    def reason(self, result: dict) -> str | None:
        metadata = unquote(str(result.get("url", "")) + " " + str(result.get("title", "")))
        if BENCHMARK.search(metadata):
            return "benchmark_url_or_title"
        if self.fingerprints:
            text = normalize(
                " ".join(
                    str(result.get(k) or "") for k in ("title", "snippet", "summary", "content")
                )
            )
            if any(text[i : i + 64] in self.fingerprints for i in range(len(text) - 63)):
                return "test_corpus_64char_match"
        return None

    def apply(self, results: list[dict]) -> tuple[list[dict], list[dict]]:
        kept, removed = [], []
        for result in results:
            reason = self.reason(result)
            if reason:
                removed.append({"url": result.get("url"), "reason": reason})
                continue
            item = {
                k: result[k]
                for k in (
                    "title",
                    "url",
                    "snippet",
                    "summary",
                    "content",
                    "authority",
                    "rerank_score",
                    "site_name",
                    "date",
                )
                if result.get(k) is not None
            }
            for key, limit in (("snippet", 1000), ("summary", 2400), ("content", 7000)):
                if key in item:
                    item[key] = item[key][:limit]
            kept.append(item)
        return kept, removed
