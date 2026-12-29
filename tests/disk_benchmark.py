"""Disk-backed P0 holdouts. Run from the checkout: python -m tests.disk_benchmark.

No external data or network access. Timings are NOT cold OS cache numbers.
The default 200 ms target is informational. Correctness failures raise.
"""
from __future__ import annotations

import gc
import json
import math
import tempfile
import time
from datetime import datetime
from pathlib import Path

from memory.archive import Archive

PROJECT = "test-edge"
DAY = "2026-12-01T09:00:00+08:00"
LEFT = "2026-12-14T00:00:00+08:00"
RIGHT = "2026-12-17T00:00:00+08:00"
HIDDEN = "ERR_WATCHDOG_409"
SERIAL = "NanoPi 串口波特率 115200"
ACTIVE = "采用 CoAP"
OLD = "采用 MQTT"
SYMBOLS = {
    "foo_bar": "call foo_bar()",
    "C++": "使用 C++ 编译",
    "src/main.rs": r"src\main.rs:42",
}


def chat(key: str, text: str, when: str = DAY) -> dict:
    stamp = int(datetime.fromisoformat(when).timestamp())
    return {
        "id": key,
        "title": key,
        "create_time": stamp,
        "current_node": "m1",
        "mapping": {
            "m1": {
                "id": "m1",
                "parent": None,
                "children": [],
                "message": {
                    "id": "m1",
                    "author": {"role": "user"},
                    "create_time": stamp,
                    "content": {"content_type": "text", "parts": [text]},
                },
            }
        },
    }


def fixture() -> tuple[list[dict], set[str]]:
    rows = []
    for i in range(5000):
        # The first group has no contiguous 串口. The second contains a true
        # substring at a word boundary to exercise actual ranking pressure.
        if i < 50:
            text = "连串接口与充电来源" * 340
        elif i < 65:
            text = "一串口令记录完成。" + "其他硬件日志" * 510
        else:
            text = "fooXbar foo%bar foobar C+ C 语言 src/mainXrs 运行日志 " * 3
        rows.append(chat(f"noise-{i}", f"{text} {i}"))
    rows.extend(chat(f"code-{i}", v) for i, v in enumerate(SYMBOLS.values()))
    rows.extend([
        chat("serial", SERIAL),
        chat("revoke", HIDDEN + " revoke-me"),
        chat("echo", f"[CTX_INJECT id=demo] {HIDDEN}"),
        chat("right", "outside-right", RIGHT),
        chat("before", "outside-left", "2026-12-13T15:59:59Z"),
    ])
    # A time-only continuation must handle collisions on the sort key.
    expected = {"at-left", "late"}
    rows.append(chat("left", "at-left", LEFT))
    rows.append(chat("late", "late", "2026-12-16T23:30:00+08:00"))
    for i in range(7):
        expected.add(f"tied-{i}")
        rows.append(chat(f"tie-{i}", f"tied-{i}", "2026-12-15T12:30:00Z"))
    branch = chat("c7", "选择协议")
    branch["current_node"] = "m42"
    for name, body in [("m41", OLD), ("m42", ACTIVE)]:
        node = chat(name, body)["mapping"]["m1"]
        node["message"]["id"] = node["id"] = name
        node["parent"] = "m1"
        branch["mapping"][name] = node
        branch["mapping"]["m1"]["children"].append(name)
    rows.append(branch)
    return rows, expected


def require(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)


def benchmark(root: Path) -> dict:
    db = root / "personal.db"
    data = root / "conversations.json"
    rows, expected = fixture()
    data.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    archive = Archive(db)
    start = time.perf_counter()
    archive.import_file(data, PROJECT)
    elapsed = time.perf_counter() - start

    def hits(q: str, limit: int = 10) -> list[dict]:
        return archive.search(q, project=PROJECT, limit=limit)["hits"]

    other = root / "other.json"
    other.write_text(json.dumps([chat("outside", HIDDEN)]), encoding="utf-8")
    archive.import_file(other, "other-project")
    require(bool(archive.search(HIDDEN, project="other-project")["hits"]), "missing outside control")
    visible = hits(HIDDEN)
    require(len(visible) == 1 and "revoke-me" in visible[0]["text"], "hidden copy or project leak")
    archive.revoke(visible[0]["id"])
    require(not hits(HIDDEN), "revoked result remained visible")
    archive.import_file(data, PROJECT)
    require(not hits(HIDDEN), "revoked result resurrected after import")

    ranked = [r["text"] for r in hits("串口", 3)]
    require(SERIAL in ranked, "short serial target not in top 3")

    timings = {}
    for query, target in SYMBOLS.items():
        samples = []
        for _ in range(25):
            t0 = time.perf_counter_ns()
            got = hits(query)
            samples.append((time.perf_counter_ns() - t0) / 1e6)
            require([r["text"] for r in got] == [target], f"literal mismatch for {query!r}")
        p95 = sorted(samples)[math.ceil(.95 * len(samples)) - 1]
        timings[query] = {"first_ms": round(samples[0], 3), "p95_ms": round(p95, 3),
                          "under_200ms": p95 < 200}

    found = []
    cursor = None
    for _ in range(len(expected) + 1):
        page = archive.search(project=PROJECT, after=LEFT, before=RIGHT, limit=2, cursor=cursor)
        require(len(page["hits"]) <= 2, "limit ignored")
        found.extend(h["text"] for h in page["hits"])
        cursor = page.get("next_cursor")
        if cursor is None:
            break
    require(cursor is None and len(found) == len(expected) and set(found) == expected,
            f"time bounds, duplicates or missing items: {found!r}")

    require(not hits("MQTT"), "inactive branch returned")
    active = hits("CoAP")
    require(len(active) == 1, "missing active branch")
    expanded = json.dumps(archive.expand(active[0]["id"], radius=3), ensure_ascii=False)
    require(OLD not in expanded and ACTIVE in expanded and "选择协议" in expanded,
            "expand lost the parent or crossed into another branch")
    return {
        "status": "5 correctness groups passed",
        "fixture_conversations": len(rows) + 1,
        "initial_import_seconds": round(elapsed, 3),
        "database_bytes_including_sidecars": sum(p.stat().st_size for p in root.glob("personal.db*")),
        "short_message_rank": ranked.index(SERIAL) + 1,
        "time_window_hits": len(found),
        "timing_scope": "on disk, same process, OS cache not cleared, 25 samples per query",
        "literal_lookup": timings,
    }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        print(json.dumps(benchmark(Path(temp)), ensure_ascii=False, indent=2))
        # Close any leftover sqlite connection cycles before Windows unlinks the file.
        gc.collect()
