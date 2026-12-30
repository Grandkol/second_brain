"""Measure local retrieval against an owner-frozen, private set of examples."""

import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from math import ceil
from threading import Event
from time import monotonic
from typing import Any

from second_brain import embeddings, search, search_index
from second_brain.local_model import LocalModel
from second_brain.search_documents import sections
from second_brain.task_versions import TaskSession


def local_search(session: TaskSession, case: dict[str, Any]) -> dict[str, Any]:
    if (
        not isinstance(case, dict)
        or type(case.get("private")) is not bool
        or not isinstance(case.get("query"), str)
        or not case["query"].strip()
    ):
        raise ValueError("Invalid query")
    state = search.State(case["private"], case["query"].strip())
    result = search.results(session, state, "Europe/Moscow")
    if result is None or isinstance(result, search.Ambiguity):
        return {"hits": [], "violation": False, "warnings": ["Уточните запрос."]}
    cards, more, snapshot = result
    hits = []
    warnings = []
    for card in cards:
        loc = card.location
        if not loc:
            warnings.append(card.text)
            continue
        if state.private and (
            not loc.private
            or (card.task and not card.task.private)
            or any(not snapshot.documents[k].private for k in card.route)
        ):
            return {"hits": [], "violation": True, "warnings": ["Проверьте доступ."]}
        section = next(
            (
                title
                for start, end, title, _ in sections(snapshot.documents[loc.id])
                if start <= loc.offset < end
            ),
            "",
        )
        hits.append(
            {
                "id": str(loc.id),
                "section": section,
                "text": card.text,
                "title": card.title,
                "url": card.url,
                "private": loc.private,
            }
        )
    if not search.unchanged(session, snapshot):
        return {
            "hits": [],
            "violation": False,
            "warnings": ["Материалы изменились. Повторите поиск."],
        }
    return {
        "hits": hits[: search.PAGE_SIZE],
        "more": more,
        "violation": False,
        "warnings": warnings,
    }


def background(session: TaskSession, done: Event) -> None:
    while not done.is_set():
        search_index.refresh(session, batch_size=8)
        done.wait(0.1)


def measure(
    session: TaskSession,
    raw: bytes,
    approved: str,
    stats: dict[str, Any],
    reduced: str | None = None,
) -> dict[str, Any]:
    if not approved or sha256(raw).hexdigest() != approved:
        raise ValueError("Unapproved sample")
    if reduced is not None and reduced != approved:
        raise ValueError("Unapproved reduced sample")
    cases = json.loads(raw)
    if not isinstance(cases, list) or not cases:
        raise ValueError("Missing cases")
    for case in cases:
        if (
            not isinstance(case, dict)
            or not case.get("query")
            or type(case.get("private")) is not bool
            or set(case) - {"query", "private", "id", "section", "url"}
            or any(
                not isinstance(v, str) or not v.strip()
                for k, v in case.items()
                if k != "private"
            )
            or "section" in case
            and "id" not in case
        ):
            raise ValueError("Invalid sample")

    def query(case: dict[str, Any]) -> tuple[bool, bool, bool]:
        result = local_search(session, case)
        expected = {k: v for k, v in case.items() if k not in ("private", "query")}
        found = result["hits"]
        correct = (
            any(expected.items() <= hit.items() for hit in found)
            if expected
            else not found
        )
        return (
            correct and not result["violation"],
            result["violation"],
            bool(result["warnings"]),
        )

    query(cases[0])
    positive = hits = empty = violations = warnings = 0
    missed = []
    times = []
    done = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(background, session, done)
        try:
            for number, case in enumerate(cases, 1):
                start = monotonic()
                correct, violation, warning = query(case)
                times.append(1000 * (monotonic() - start))
                violations += violation
                warnings += warning
                if "id" in case or "url" in case:
                    positive += 1
                    hits += correct
                else:
                    empty += correct and not warning
                if not correct or (warning and "id" not in case and "url" not in case):
                    missed.append(number)
        finally:
            done.set()
        worker.result()
    negative = len(cases) - positive
    p95 = sorted(times)[ceil(0.95 * len(times)) - 1]
    model = embeddings.configured(session) if stats["model"] else None
    real = (
        type(model) is LocalModel
        and model.name == "minilm"
        and model.key == stats["model"]
    )
    complete = positive >= 20 and negative >= 5
    passed = (
        real
        and not warnings
        and not violations
        and not stats["missing"]
        and not stats["pending"]
        and not stats["incomplete"]
        and positive > 0
        and negative > 0
        and hits * 10 >= positive * 9
        and empty * 5 >= negative * 4
        and p95 <= 2000
    )
    return {
        "fingerprint": stats["fingerprint"],
        "corpus": stats["corpus"],
        "reduced_approval": reduced,
        "sample": approved,
        "model": stats["model"],
        "minilm": real,
        "positive": positive,
        "hits": hits,
        "negative": negative,
        "empty": empty,
        "violations": violations,
        "warnings": warnings,
        "missed": missed,
        "warm_p95_ms": p95,
        "personal_passed": passed and complete,
        "reduced_passed": passed and not complete and reduced == approved,
    }
