"""Stage 5 AC-20. Score only the labels present in the synced Vault."""

from pathlib import Path
from shutil import copy2
from typing import NamedTuple
from uuid import uuid4

import pytest

from tests.integration import organization_corpus as rules
from tests.integration import organization_minilm as semantic
from tests.integration.scenario import Scenario
from tests.integration.test_task_article_plans import read
from tests.integration.test_task_knowledge import answer, choose, settings
from tests.integration.test_task_search import record

pytestmark = pytest.mark.usefixtures("database", "offline_ai")

type Case = rules.Case | semantic.Case
type Labels = set[tuple[str, str]]


def approve(app: Scenario, categories: tuple[str, ...], tags: tuple[str, ...]) -> None:
    choose(app, "Изменить", settings(app))
    answer(app, ", ".join((*categories, *("#" + tag for tag in tags))))
    choose(app, "Принять")


def submit(app: Scenario, case: Case, number: int) -> Path:
    if case.kind in {"digest", "summary"}:
        scope = "private: true\n" if case.private else ""
        return record(
            app.vault / f"{uuid4()}.md", case.text, f"type: {case.kind}\n{scope}"
        )
    before = set(app.vault.rglob("*.md"))
    if case.private:
        app.message("/save_private", number - 1)
    receipt = app.message(f"/{case.kind} {case.text}", number)
    assert ("🔒" in receipt.text) == case.private
    (path,) = set(app.vault.rglob("*.md")) - before
    return path.rename(path.with_name(f"{uuid4()}.md")) if case.kind == "note" else path


def assignments(app: Scenario, cases: tuple[Case, ...]) -> dict[str, Labels]:
    originals = {}
    device = app.vault.parent / "device"
    device.mkdir()
    for i, case in enumerate(cases):
        path = submit(app, case, 1000 + i * 2)
        local = device / f"{uuid4()}.md"
        copy2(path, local)
        local.write_text(local.read_text().replace("---\n", "---\nowner: test\n", 1))
        copy2(local, path)
        original = read(local)
        assert original.get("private", False) is case.private
        assert original.get("type", "note") == case.kind
        assert case.text in local.read_text()
        assert "categories" not in original and "tags" not in original
        originals[path] = original

    assert len({doc["id"] for doc in originals.values()}) == len(cases)
    assert len({p.stem for p in originals}) == len(cases)
    app.restart()
    app.restart()
    result = {}
    for path, original in originals.items():
        doc = read(path)
        added: Labels = set()
        for field in ("categories", "tags"):
            if field not in doc:
                continue
            values = doc.pop(field)
            assert (
                isinstance(values, list) and values and len(values) == len(set(values))
            )
            added.update((field, value) for value in values)
        assert doc == original
        result[path.stem] = added
    return result


class Score(NamedTuple):
    incomplete: tuple[int, ...]
    correct: int
    total: int
    review_writes: int
    skip_writes: int


def score(clear: tuple[Case, ...], labels: list[Labels]) -> Score:
    assert len(clear) == 24 and len(labels) == 40
    incomplete = []
    correct = 0
    for i, (case, added) in enumerate(zip(clear, labels), 1):
        required = {("categories", c) for c in case.categories}
        required.update(("tags", t) for t in case.tags)
        allowed = required.copy()
        if isinstance(case, rules.Case):
            allowed.update(("categories", c) for c in case.optional_categories)
            allowed.update(("tags", t) for t in case.optional_tags)
        if not required <= added <= allowed:
            incomplete.append(i)
        correct += len(added & allowed)
    return Score(
        tuple(incomplete),
        correct,
        sum(map(len, labels)),
        sum(map(bool, labels[24:34])),
        sum(map(bool, labels[34:])),
    )


def test_local_dictionary_quality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SEARCH_MODEL", raising=False)
    (tmp_path / "vault").mkdir()
    app = Scenario(tmp_path / "vault")
    approve(app, rules.CATEGORIES, rules.TAGS)
    assert len(rules.REVIEW) == 10 and len(rules.SKIP) == 6
    labels = assignments(app, rules.CLEAR + rules.REVIEW + rules.SKIP)
    result = score(rules.CLEAR, list(labels.values()))
    print(result)
    assert len(rules.CLEAR) - len(result.incomplete) >= 20
    assert result.review_writes == result.skip_writes == 0
    assert result.total > 0 and result.correct / result.total >= 0.95
