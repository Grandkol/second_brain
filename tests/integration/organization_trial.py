"""Opt-in AC-20 measurement using local MiniLM assets and the real /review queue."""

from math import hypot, sumprod
from pathlib import Path
from uuid import uuid4

import pytest

from second_brain.embeddings import profile
from tests.integration import organization_minilm as corpus
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_knowledge import choose
from tests.integration.test_task_organization_quality import (
    Labels,
    approve,
    assignments,
    score,
)
from tests.integration.test_task_personal_rules import mark
from tests.integration.test_task_search import record

pytestmark = pytest.mark.usefixtures("database", "offline_ai")
CASES = corpus.CLEAR + corpus.REVIEW + corpus.SKIP


def history(app: Scenario) -> dict[Path, bytes]:
    paths = [
        record(
            app.vault / f"{uuid4()}.md",
            case.text,
            "private: true\n" if case.private else "",
        )
        for case in corpus.HISTORY
    ]
    app.restart()
    for path, case in zip(paths, corpus.HISTORY, strict=True):
        (category,) = case.categories
        mark(path, category)
    originals = {path: path.read_bytes() for path in paths}
    app.restart()
    return originals


def suggestions(app: Scenario, labels: dict[str, Labels]) -> dict[str, Labels]:
    proposed: dict[str, Labels] = {name: set() for name in labels}
    records = dict(zip(labels, CASES, strict=True))
    card = app.message("/review", 2000)
    seen = set()
    while "Далее" in visible(card) and card.text not in seen:
        seen.add(card.text)
        for line in card.text.splitlines():
            if " · Похожие подтверждённые примеры" in line:
                name = line.split(". ", 1)[1].split(" · ")[0]
                value = card.text.split("«", 1)[1].split("»")[0]
                assert "добавить категорию" in card.text
                assert records[name].private == ("🔒" in card.text)
                proposed[name].add(("categories", value))
        card = choose(app, "Ещё записи" if "Ещё записи" in visible(card) else "Далее")
    return proposed


def verify_evidence(proposals: list[Labels]) -> None:
    """Independently check the support for each suggestion on the original texts."""
    model = profile("minilm")
    history_vectors = model.encode([c.text for c in corpus.HISTORY], query=False)
    vectors = model.encode([c.text for c in CASES], query=False)
    for case, vector, proposed in zip(CASES, vectors, proposals, strict=True):
        if not proposed:
            continue
        ranked = sorted(
            (
                sumprod(vector, other) / (hypot(*vector) * hypot(*other)),
                index,
            )
            for index, other in enumerate(history_vectors)
            if corpus.HISTORY[index].private == case.private
        )
        for similarity, index in ranked[-3:]:
            assert similarity >= model.threshold
            assert proposed == {
                ("categories", c) for c in corpus.HISTORY[index].categories
            }


@pytest.mark.parametrize("minilm", [False, True], ids=["dictionary", "minilm"])
def test_suggestions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, minilm: bool
) -> None:
    if minilm:
        monkeypatch.setenv("SEARCH_MODEL", "minilm")
    else:
        monkeypatch.delenv("SEARCH_MODEL", raising=False)
    vault = tmp_path / "vault"
    vault.mkdir()
    app = Scenario(vault)
    approve(app, corpus.CATEGORIES, corpus.TAGS)
    sources = history(app)
    labels = assignments(app, CASES)
    assert all(path.read_bytes() == data for path, data in sources.items())
    actual = score(corpus.CLEAR, list(labels.values()))
    print("Automatic", actual)
    proposed = suggestions(app, labels)
    print("Proposed for cases", [i for i, v in enumerate(proposed.values(), 1) if v])
    suggestions_only = score(corpus.CLEAR, list(proposed.values()))
    print(
        "Suggestions matching required labels",
        suggestions_only.correct,
        "of",
        suggestions_only.total,
        "including",
        suggestions_only.review_writes,
        "suggestions on review cases",
    )
    simulated = score(corpus.CLEAR, [v | proposed[k] for k, v in labels.items()])
    print("Hypothetical unrestricted writes", simulated)
    if minilm:
        verify_evidence(list(proposed.values()))
    assert any(proposed.values()) == minilm
    assert actual.review_writes == actual.skip_writes == simulated.skip_writes == 0
    assert actual.incomplete == tuple(range(1, len(corpus.CONTEXTUAL) + 1))
    assert actual.correct == actual.total == len(corpus.EXACT)
    assert not any(list(labels.values())[: len(corpus.CONTEXTUAL)])
