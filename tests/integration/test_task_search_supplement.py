import json
from collections import Counter
from hashlib import sha256
from pathlib import Path

from tests.integration import search_corpus


def test_supplement_is_independent_and_reproducible(tmp_path: Path) -> None:
    from tests.integration import search_supplement

    assert sha256(Path(search_corpus.__file__).read_bytes()).hexdigest() == (
        "107ca870b17f0a21089d9764f7658fb04397d801f825df7e825df8134387e68f"
    )
    assert sha256(Path(search_supplement.__file__).read_bytes()).hexdigest() == (
        "9ea962331e52ab0b739bf8ffa99a9cbac5f19d930ed05e88c8a8aafa97c4a92e"
    )

    def vault(name: str) -> Path:
        path = tmp_path / name
        path.mkdir()
        return path

    def files(path: Path) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in path.glob("*.md")}

    primary = vault("primary")
    before = search_corpus.build(primary)
    diagnostic = vault("diagnostic")
    cases = search_supplement.build(diagnostic)
    assert Counter(c.group for c in cases) == {
        "ru_ru": 8,
        "ru_en": 6,
        "en_ru": 6,
        "empty": 10,
    }
    assert all((c.target is None) == (c.group == "empty") for c in cases)
    assert len({c.query.casefold() for c in before + cases}) == 100
    targets = [c.target for c in before + cases if c.target]
    assert len({t.uid for t in targets}) == 80
    assert len({t.url for t in targets}) == 80
    assert len({t.quote for t in targets}) == 80
    assert len(files(diagnostic)) == 35
    assert files(primary).keys().isdisjoint(files(diagnostic))
    rendered = json.dumps(
        [cases, sorted((p.name, p.read_text()) for p in diagnostic.glob("*.md"))],
        default=str,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    assert sha256(rendered.encode()).hexdigest() == (
        "87562d3d4d6609e0ef4d520d1e9099483022938f489638cb3ba26990900f8826"
    )
    second = vault("second")
    assert search_supplement.build(second) == cases
    assert files(second) == files(diagnostic)
    restored = vault("restored")
    assert search_corpus.build(restored) == before
    assert files(restored) == files(primary)
