"""Offline Telegram retrieval benchmark for a disposable PostgreSQL cluster."""

import json
import logging
import os
import re
import resource
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from typing import NamedTuple
from unittest.mock import patch
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from second_brain.local_model import local_model
from second_brain.search import card
from second_brain.search_index import refresh
from second_brain.task_versions import TaskSession
from tests.integration import scenario
from tests.integration.scenario import Scenario, visible
from tests.integration.search_corpus import Case, Target, build
from tests.test_capture import OWNER


class Outcome(NamedTuple):
    hit: bool
    ms: int
    error: bool = False


def measure(app: Scenario, query: str, target: Target | None) -> Outcome:
    first = len(app.messages)
    # The Telegram reply contains the URL only. Inspect the selected passage
    # before presentation so a correct URL with the wrong section still fails.
    with patch("second_brain.search.card", wraps=card) as selected:
        start = monotonic()
        app.message("/search " + query, 1000 + first)
    messages = app.messages[first:]
    if len(messages) != 1:
        return Outcome(False, 0, error=True)
    message = messages[0]
    ms = ceil((app.attempted[id(message)] - start) * 1000)
    empty = message.text == "Совпадений нет. Измените запрос."
    if not empty and (
        "Фильтры" not in visible(message).splitlines() or "⚠️" in message.text
    ):
        return Outcome(False, ms, error=True)
    if target is None or empty:
        return Outcome(target is None and empty, ms)
    for call in selected.call_args_list[:5]:
        doc, passage, _, _ = call.args
        if (
            doc.id != target.uid
            or doc.url != target.url
            or target.url not in message.text.splitlines()
        ):
            continue
        if not target.section:
            return Outcome(passage.field == "url" and query == target.url, ms)
        if target.section == "Мой комментарий" and passage.field != "comment":
            return Outcome(False, ms)
        return Outcome(
            passage.section == target.section
            and target.quote in passage.text.splitlines(),
            ms,
        )
    return Outcome(False, ms)


def cross(row: dict[str, int]) -> int:
    return row["ru_en"] + row["en_ru"]


def eligible(row: dict[str, int], words: dict[str, int]) -> bool:
    return (
        row["ru_ru"] + cross(row) >= 54
        and min(row["ru_ru"], row["ru_en"], row["en_ru"]) >= 16
        and cross(row) > cross(words)
        and row["empty"] >= 9
        and row["fast"] >= 67
        and row["signals_ok"] == 1
        and row["alarm1_overlap_us"] > 0
    )


def unload() -> None:
    if name := os.getenv("SEARCH_MODEL"):
        local_model(Path(os.environ["SEARCH_MODELS_DIR"]), name).close()


def snapshot(vault: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()}


def trial(
    vault: Path, seed: Callable[[Path], list[Case]], *, background: bool
) -> dict[str, int]:
    for minute in (1, 2):
        (vault / f"alarm{minute}.md").write_text(
            f"---\nid: {UUID(int=minute)}\ncreated: '2026-10-05T20:30:00Z'\n"
            f"type: task\nstatus: active\ndue: '2026-10-06T01:0{minute}'\n"
            f"timezone: Europe/Moscow\nreminders: [due]\n---\nКонтроль {minute}"
        )
    app = Scenario(vault)
    session = TaskSession(scenario.DB, vault, app.bot.id, OWNER)
    cases = seed(vault)
    original = snapshot(vault)
    unload()
    metrics = {
        "ru_ru": 0,
        "ru_en": 0,
        "en_ru": 0,
        "empty": 0,
        "errors": 0,
        "fast": 0,
        "scans": 0,
        "signals": 0,
        "signals_ok": 1,
    }

    def signal(minute: int) -> tuple[float, float]:
        due = f"2026-10-05T22:0{minute}:00Z"
        start = monotonic()
        delivered = app.tick(due)
        latency = [ceil((app.attempted[id(m)] - start) * 1000) for m in delivered]
        metrics[f"alarm{minute}_ms"] = max(latency, default=-1)
        repeated = app.tick(due)
        metrics["signals"] += len(delivered) + len(repeated)
        if (
            len(delivered) != 1
            or repeated
            or f"Контроль {minute}" not in delivered[0].text
            or latency[0] >= 60000
        ):
            metrics["signals_ok"] = 0
        return start, app.attempted[id(delivered[0])] if delivered else start

    stop = Event()

    def scan() -> None:
        if background:
            while True:
                refresh(session, batch_size=32)
                metrics["scans"] += 1
                if stop.wait(1):
                    break

    started = Event()

    def initialize() -> tuple[float, float]:
        start = monotonic()
        started.set()
        refresh(session)
        return start, monotonic()

    with ThreadPoolExecutor(max_workers=1) as pool:
        building = pool.submit(initialize)
        started.wait()
        due, attempted = signal(1)
        start, end = building.result()
        metrics["build_ms"] = ceil((end - start) * 1000)
        metrics["alarm1_start_us"] = int((due - start) * 1_000_000)
        metrics["alarm1_attempt_us"] = int((attempted - start) * 1_000_000)
        metrics["alarm1_overlap_us"] = max(
            0, int((min(end, attempted) - due) * 1_000_000)
        )
        unload()
        with psycopg.connect(scenario.DB) as db:
            size = db.execute(
                """SELECT sum(pg_total_relation_size(oid)) FROM pg_class
                WHERE relkind='r' AND relname LIKE 'search_%'"""
            ).fetchone()
            assert size
            metrics["index_bytes"] = int(size[0])

        bookmark = next(
            c.target
            for c in cases
            if c.target and c.target.section == "Мой комментарий"
        )
        worker = pool.submit(scan)
        try:
            cold = measure(
                app, bookmark.url, Target(bookmark.uid, bookmark.url, "", "")
            )
            metrics["cold_ms"] = cold.ms
            if not cold.hit:
                raise RuntimeError("Cold control failed")
            timings = []
            for n, case in enumerate(cases):
                if n == len(cases) // 2:
                    signal(2)
                result = measure(app, case.query, case.target)
                timings.append(result.ms)
                metrics[case.group] += int(result.hit)
                metrics["errors"] += int(result.error)
                metrics["fast"] += int(not result.error and result.ms <= 2000)
            for p in (50, 95, 100):
                metrics[f"p{p}_ms"] = sorted(timings)[ceil(len(timings) * p / 100) - 1]
        finally:
            stop.set()
            worker.result()

    if snapshot(vault) != original:
        raise RuntimeError("Unexpected write")
    first = cases[0].target
    assert first
    path = vault / f"{first.uid}.md"
    updated = first._replace(quote="Пометка редакции SBUPDATE.")
    path.write_text(path.read_text().replace(first.quote, updated.quote))
    changed = snapshot(vault)
    start, end = initialize()
    metrics["update_ms"] = ceil((end - start) * 1000)
    if not measure(app, "SBUPDATE", updated).hit or snapshot(vault) != changed:
        raise RuntimeError("Update control failed")
    unload()
    return metrics


def check_dsn(dsn: str) -> None:
    options = conninfo_to_dict(dsn)
    host = Path(str(options.get("host", "")))
    if (
        set(options) != {"host", "port", "dbname"}
        or options["dbname"] != "sb4_bench"
        or not str(options["port"]).isdigit()
        or not host.is_absolute()
        or "," in str(host)
        or not host.is_dir()
        or host.resolve() != host
        or host.stat().st_uid != os.getuid()
        or host.stat().st_mode & 0o077
        or os.getenv("PGHOSTADDR")
        or os.getenv("PGSERVICE")
    ):
        raise ValueError("Isolated socket required")


PROFILES = ("words", "e5", "minilm")
LOADS = (False, True)


def rank(rows: dict[tuple[str, bool], dict[str, int]]) -> list[str]:
    if rows.keys() != {(name, bg) for name in PROFILES for bg in LOADS}:
        raise ValueError("Missing condition")
    if any(
        not row["signals_ok"] or row["alarm1_overlap_us"] <= 0 for row in rows.values()
    ):
        return []
    scores = {}
    for model in PROFILES[1:]:
        pair = [rows[model, bg] for bg in LOADS]
        if all(eligible(rows[model, bg], rows["words", bg]) for bg in LOADS):
            scores[model] = (
                -sum(map(cross, pair)),
                max(r["p95_ms"] for r in pair),
                max(r["peak_kib"] for r in pair),
            )
    return sorted(scores, key=scores.__getitem__)


def run(profile: str, background: bool) -> dict[str, int]:
    if profile not in PROFILES:
        raise ValueError("Invalid benchmark profile")
    dsn = os.environ["BENCHMARK_DSN"]
    check_dsn(dsn)
    name = f"sb4_{profile}_{int(background)}"
    with psycopg.connect(dsn, autocommit=True) as db:
        if db.execute("SHOW listen_addresses").fetchone() != ("",):
            raise ValueError("Unexpected TCP listener")
        db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    scenario.DB = make_conninfo(dsn, dbname=name)
    os.environ["SEARCH_MODEL"] = "" if profile == "words" else profile
    start = monotonic()
    initial = resource.getrusage(resource.RUSAGE_SELF)
    with (
        TemporaryDirectory() as folder,
        patch("socket.socket.connect", side_effect=OSError) as connect,
        patch("socket.getaddrinfo", side_effect=OSError) as resolve,
    ):
        row = trial(Path(folder), build, background=background)
        if connect.called or resolve.called:
            raise RuntimeError("Unexpected connection")
    row["elapsed_ms"] = ceil((monotonic() - start) * 1000)
    usage = resource.getrusage(resource.RUSAGE_SELF)
    child = resource.getrusage(resource.RUSAGE_CHILDREN)
    row["app_kib"] = usage.ru_maxrss
    row["worker_kib"] = child.ru_maxrss
    row["peak_kib"] = usage.ru_maxrss + child.ru_maxrss
    row["cpu_ms"] = ceil(
        (
            usage.ru_utime
            + usage.ru_stime
            + child.ru_utime
            + child.ru_stime
            - initial.ru_utime
            - initial.ru_stime
        )
        * 1000
    )
    return row


def compare() -> None:
    revision = os.environ["BENCHMARK_REVISION"]
    if not re.fullmatch("[a-f0-9]{40}", revision) or not __debug__:
        raise ValueError("Invalid invocation")
    corpus = sha256(
        Path(__file__).with_name("search_corpus.py").read_bytes()
    ).hexdigest()
    rows = {}
    for profile in PROFILES:
        for bg in LOADS:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "tests.integration.search_benchmark",
                    profile,
                    str(int(bg)),
                ],
                capture_output=True,
                check=True,
                timeout=600,
            )
            row = json.loads(result.stdout)
            rows[profile, bg] = row
            print(json.dumps(dict(profile=profile, background=bg, **row)), flush=True)
    print(
        json.dumps(
            {
                "status": "measured",
                "revision": revision,
                "corpus": corpus,
                "ranking": rank(rows),
            }
        )
    )


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        if len(sys.argv) == 1:
            compare()
        else:
            print(json.dumps(run(sys.argv[1], bool(int(sys.argv[2])))))
    except Exception:  # noqa: BLE001 - never emit source data or driver diagnostics
        print(json.dumps({"status": "failed"}))
        sys.exit(1)
