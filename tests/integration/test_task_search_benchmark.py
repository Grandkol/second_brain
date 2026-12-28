from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest

from tests.integration.scenario import Scenario
from tests.integration.search_benchmark import measure
from tests.integration.search_corpus import Target
from tests.integration.test_task_search_semantic import Topics

isolated = pytest.mark.usefixtures("database", "offline_ai")


@isolated
def test_benchmark_requires_original_section_and_uuid(tmp_path: Path) -> None:
    uid = uuid4()
    url = "https://example.invalid/storm?a=1&b=2"
    quote = "Сильный снег засыпал дорогу."
    path = tmp_path / "Weather.md"
    path.write_text(
        f"---\nid: {uid}\ntype: article\nurl: {url}\n---\n"
        f"## Лето\n\nТёплый ветер.\n\n## Январь\n\n{quote}"
    )
    target = Target(uid, url, "Январь", quote)
    with patch("second_brain.embeddings.configured", return_value=Topics()):
        app = Scenario(tmp_path)
        assert measure(app, "blizzard", target).hit
        assert not measure(app, "blizzard", target._replace(uid=uuid4())).hit
        other = target._replace(section="Лето", quote="Тёплый ветер.")
        assert not measure(app, "blizzard", other).hit
        assert measure(app, "magenta", None).hit


@isolated
def test_benchmark_rejects_fallback_and_checks_bookmark_field(tmp_path: Path) -> None:
    uid = uuid4()
    url = "https://example.invalid/paint?brush=red&kit=2"
    quote = "Сравнить красные кисти."
    path = tmp_path / "Brushes.md"
    path.write_text(
        f"---\nid: {uid}\ntype: bookmark\nurl: {url}\n---\n"
        f"## Мой комментарий\n\n{quote}"
    )
    target = Target(uid, url, "Мой комментарий", quote)
    model = Topics()
    with patch("second_brain.embeddings.configured", return_value=model):
        app = Scenario(tmp_path)
        assert measure(app, "кисти", target).hit
        assert measure(app, url, Target(uid, url, "", "")).hit
        assert not measure(app, "кисти", Target(uid, url, "", "")).hit
        assert not measure(app, "кисти", target._replace(url=url[:-1])).hit
        with patch.object(model, "encode", side_effect=TimeoutError):
            for query, answer in (("кисти", target), ("olive", None)):
                result = measure(app, query, answer)
                assert result.error and not result.hit


def test_benchmark_freezes_the_bilingual_corpus(tmp_path: Path) -> None:
    from collections import Counter

    from tests.integration.search_corpus import build

    cases = build(tmp_path)
    assert Counter(c.group for c in cases) == {
        "ru_ru": 20,
        "ru_en": 20,
        "en_ru": 20,
        "empty": 10,
    }
    assert len({c.query for c in cases}) == 70
    targets = [c.target for c in cases if c.target]
    assert len({t.uid for t in targets}) == 60
    assert len({t.url for t in targets}) == 60
    assert sum(t.section == "Мой комментарий" for t in targets) == 6
    files = list(tmp_path.glob("*.md"))
    assert len(files) > 60 and sum(len(f.read_text()) > 4000 for f in files) >= 3
    for target in targets:
        text = (tmp_path / f"{target.uid}.md").read_text()
        assert {
            f"id: {target.uid}",
            f"url: {target.url}",
            f"## {target.section}",
            target.quote,
        } <= set(text.splitlines())


def test_benchmark_gate_requires_every_direction_load_and_signal() -> None:
    from tests.integration.search_benchmark import eligible

    good = {
        "ru_ru": 18,
        "ru_en": 20,
        "en_ru": 16,
        "empty": 9,
        "fast": 67,
        "signals_ok": 1,
        "alarm1_overlap_us": 10,
    }
    words = good | {"ru_en": 0, "en_ru": 0}
    assert eligible(good, words)
    for change in (
        {"ru_ru": 17},
        {"ru_ru": 20, "en_ru": 15},
        {"empty": 8},
        {"fast": 66},
        {"signals_ok": 0},
        {"alarm1_overlap_us": 0},
    ):
        assert not eligible(good | change, words)
    assert not eligible(good, good)


@isolated
def test_benchmark_smoke_uses_dispatcher_and_timed_signals(tmp_path: Path) -> None:
    from tests.integration.search_benchmark import trial
    from tests.integration.search_corpus import Case

    def seed(folder: Path) -> list[Case]:
        uid = uuid4()
        url = "https://example.invalid/storm?a=1&b=2"
        quote = "Сильный снег засыпал дорогу."
        (folder / f"{uid}.md").write_text(
            f"---\nid: {uid}\ntype: bookmark\nurl: {url}\n---\n"
            f"## Мой комментарий\n\n{quote}"
        )
        return [
            Case("en_ru", "blizzard", Target(uid, url, "Мой комментарий", quote)),
            Case("empty", "magenta", None),
        ]

    with patch("second_brain.embeddings.configured", return_value=Topics()):
        metrics = trial(tmp_path, seed, background=True)
    assert 0 < metrics["alarm1_overlap_us"] <= metrics["build_ms"] * 1000
    assert metrics["signals_ok"] and metrics["signals"] == 2
    assert metrics["empty"] == metrics["en_ru"] == 1
    assert metrics["errors"] == 0 and metrics["scans"] > 0
    assert metrics["index_bytes"] > 0


def test_benchmark_rejects_external_database(tmp_path: Path) -> None:
    from tests.integration.search_benchmark import check_dsn

    tmp_path.chmod(0o700)
    for dsn in (
        "host=example.invalid port=5432 dbname=sb4_bench",
        f"host={tmp_path} port=5432 dbname=postgres",
        f"host={tmp_path} hostaddr=127.0.0.1 port=5432 dbname=sb4_bench",
    ):
        with pytest.raises(ValueError):
            check_dsn(dsn)
    check_dsn(f"host={tmp_path} port=5432 dbname=sb4_bench")


def test_benchmark_ranks_only_complete_pairs() -> None:
    from tests.integration.search_benchmark import rank

    good = {
        "ru_ru": 18,
        "ru_en": 20,
        "en_ru": 16,
        "empty": 9,
        "fast": 67,
        "signals_ok": 1,
        "alarm1_overlap_us": 10,
        "p95_ms": 710,
        "peak_kib": 950000,
    }
    rows = {("words", bg): good | {"ru_en": 0, "en_ru": 0} for bg in (False, True)}
    for bg in (False, True):
        rows["minilm", bg] = good
        rows["e5", bg] = good | {"en_ru": 17, "p95_ms": 900}
    assert rank(rows) == ["e5", "minilm"]
    rows["e5", True]["empty"] = 8
    assert rank(rows) == ["minilm"]
    rows["minilm", True]["signals_ok"] = 0
    assert rank(rows) == []
    del rows["minilm", False]
    with pytest.raises(ValueError):
        rank(rows)
