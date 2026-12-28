import logging
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from second_brain.ai import Model, Provider
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_ai import Wire
from tests.integration.test_task_search import record, search

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


class Topics:
    key = "test-topics"
    threshold = heading_threshold = 0.6

    def encode(self, texts: list[str], *, query: bool) -> list[list[float]]:
        result = []
        for text in texts:
            topic = (
                [1.0, 0.0, 0.0]
                if (query and "браузере" in text) or "recorded clicks" in text
                else [0.7, 0.0, 0.7]
                if "browsing" in text
                else [0.0, 1.0, 0.0]
                if "снег" in text or "blizzard" in text
                else [0.0, 0.0, -1.0 if query else 1.0]
            )
            result.append(topic + [0.0] * 381)
        return result


def test_bilingual_search_opens_original_section(tmp_path: Path) -> None:
    replay = "Record a browsing session and replay recorded clicks in another tab."
    url = "https://example.invalid/browser-trails"
    record(
        tmp_path / "Trails.md",
        "# README\n\n## Start\n\nSetup\n\n## Replay\n\n" + replay,
        f"type: article\nsource_kind: github\nurl: {url}\n",
    )
    for n in range(6):
        record(tmp_path / f"Tool{n}.md", f"Record browsing session number {n}.")
    record(tmp_path / "Зима.md", "## Буран\n\nОт сильного снега дороги замело.")
    with patch("second_brain.embeddings.configured", return_value=Topics()):
        app = Scenario(tmp_path)
        cards = search(
            app,
            "/search Помнишь, я присылал репозиторий, который повторяет мои действия в браузере?",
        )
        (hit,) = cards
        assert url in hit.text.split("\n\n")[1] and replay not in hit.text
        assert "Setup" not in hit.text and "1. Читать" not in visible(hit)
        reverse = search(app, "/search blizzard")[0]
        assert "Буран" in reverse.text and "снега" in reverse.text
        app.click(reverse, "Читать")
        assert "От сильного снега дороги замело." in app.messages[-1].text


def test_local_failure_keeps_address_and_budget(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken(Topics):
        def encode(self, texts: list[str], *, query: bool) -> list[list[float]]:
            raise RuntimeError(f"source-marker {texts}")

    caplog.set_level(logging.DEBUG)
    wire = Wire()
    url = "https://example.invalid/snow-marker"
    record(
        tmp_path / "Storm.md",
        "Прогноз снега snowflake-marker",
        f"type: article\nurl: {url}\nprivate: true\n",
    )
    with patch("second_brain.embeddings.configured", return_value=Broken()):
        app = Scenario(
            tmp_path,
            provider=Provider(
                (Model("quick", "Fast", fixed=Decimal("0.03")),), transport=wire
            ),
        )
        for i in (0, 10):
            if i:
                app.message("/budget 0", i)
            before = app.message("/budget", i + 1).text
            output = "\n".join(c.text for c in search(app, "/search " + url))
            assert (
                "Найдена ссылка" in output and url in output and "по словам" in output
            )
            assert "недоступ" in output
            assert url in search(app, "/search прогноз")[0].text
            assert "по словам" in search(app, "/private blizzard-marker")[0].text
            assert app.message("/budget", i + 2).text == before
    assert not wire.bodies
    assert not any(
        term in caplog.text
        for term in (
            "source-marker",
            "snow-marker",
            "snowflake-marker",
            "blizzard-marker",
        )
    )


def test_missing_local_worker_offers_word_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SEARCH_MODEL", "e5")
    monkeypatch.setenv("SEARCH_MODELS_DIR", str(tmp_path / "missing"))
    record(tmp_path / "Box.md", "Скрепка упала.")
    app = Scenario(tmp_path)
    output = "\n".join(c.text for c in search(app, "/search скрепка"))
    assert "Скрепка упала." in output and "по словам" in output and "недоступ" in output


def test_semantic_passage_beats_generic_title_and_rejects_unrelated(
    tmp_path: Path,
) -> None:
    record(
        tmp_path / "Storm.md",
        "## Архив\n\nТаблица температур\n\n## Январь\n\nСильный снег засыпал дорогу.",
        "title: Blizzard\n",
    )
    for n in range(6):
        record(tmp_path / f"Glossary{n}.md", f"Blizzard software {n}")
    with patch("second_brain.embeddings.configured", return_value=Topics()):
        app = Scenario(tmp_path)
        hit = search(app, "/search blizzard")[0]
        assert "Январь" in hit.text.split("\n\n")[1]
        app.click(hit, "1. Читать")
        assert "засыпал дорогу" in app.messages[-1].text
        miss = search(app, "/search magenta")[0]
        assert "Совпадений нет" in miss.text and "запрос" in miss.text


def test_semantic_scope_after_delayed_response_and_access_change(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from shutil import copytree

    class Delayed(Topics):
        def encode(self, texts: list[str], *, query: bool) -> list[list[float]]:
            vectors = super().encode(texts, query=query)
            if query and "late" in texts[0]:
                (vault / "Public.md").unlink()
                (vault / "Home" / ".private").unlink()
            return vectors

    caplog.set_level(logging.DEBUG)
    desk = tmp_path / "desktop"
    vault = tmp_path / "server"
    record(desk / "Public.md", "Снова выпал снег public-marker")
    record(
        desk / "Home" / "Private.md",
        "Падает снег protected-marker",
        "type: article\nurl: https://example.invalid/snow-address\n",
    )
    (desk / "Home" / ".private").touch()
    copytree(desk, vault)
    wire = Wire()
    with patch("second_brain.embeddings.configured", return_value=Delayed()):
        app = Scenario(
            vault,
            provider=Provider(
                (Model("quick", "Fast", fixed=Decimal("0.03")),), transport=wire
            ),
        )
        before = app.message("/budget", 4).text
        results = search(app, "/search blizzard-query")
        (page,) = results
        parts = page.text.split("\n\n")[1:]
        assert any("public-marker" in c and "🔒" not in c for c in parts)
        assert any("snow-address" in c and "🔒" in c for c in parts)
        assert "protected-marker" not in page.text
        assert app.message("/budget", 5).text == before
        app.message("/budget 0", 6)
        zero = app.message("/budget", 7).text
        assert [c.text for c in search(app, "/search blizzard-query")] == [
            c.text for c in results
        ]
        private = search(app, "/private blizzard-query")
        assert not any("public-marker" in c.text for c in private)
        secret = next(c for c in private if "snow-address" in c.text)
        assert app.message("/budget", 8).text == zero
        assert (desk / "Public.md").read_bytes() == (vault / "Public.md").read_bytes()
        assert (desk / "Home" / "Private.md").read_bytes() == (
            vault / "Home" / "Private.md"
        ).read_bytes()
        late = search(app, "/private blizzard late")
        assert not any(
            "protected-marker" in c.text or "snow-address" in c.text for c in late
        )
        assert not any(
            "public-marker" in c.text for c in search(app, "/search blizzard")
        )
        app.click(secret, "Фильтры")
        assert "Обновить" in visible(app.messages[-1])
        assert "protected-marker" not in app.messages[-1].text
    assert not wire.bodies
    assert not any(
        key in caplog.text
        for key in (
            "blizzard-query",
            "public-marker",
            "protected-marker",
            "snow-address",
        )
    )


def test_minilm_rejects_weak_neighbors_but_keeps_exact_terms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def encode(texts: list[str], *, query: bool) -> list[list[float]]:
        def topic(text: str) -> list[float]:
            if query:
                return [0.0, 1.0] if "sailboat" in text else [1.0, 0.0]
            return [1.0, 2.0] if "яхты" in text else [0.0, -1.0]

        return [topic(text) + [0.0] * 382 for text in texts]

    monkeypatch.setenv("SEARCH_MODEL", "minilm")
    record(tmp_path / "Harbor.md", "## Причал\n\nШвартовка яхты у пирса.")
    with patch("second_brain.local_model.LocalModel.encode", side_effect=encode):
        app = Scenario(tmp_path)
        assert "Совпадений нет" in search(app, "/search submarine repairs")[0].text
        assert "яхты" in search(app, "/search docking a sailboat")[0].text
        assert "яхты" in search(app, "/search швартовка")[0].text


def test_minilm_requires_stronger_similarity_for_standalone_headings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def encode(texts: list[str], *, query: bool) -> list[list[float]]:
        def topic(text: str) -> list[float]:
            if query:
                return [3.0, 4.0] if "travel" in text else [1.0, 0.0]
            return [3.0, 4.0] if "Путешествия" in text else [0.0, -1.0]

        return [topic(text) + [0.0] * 382 for text in texts]

    monkeypatch.setenv("SEARCH_MODEL", "minilm")
    record(tmp_path / "Путешествия.md", "Отель у озера.")
    record(tmp_path / "Journal.md", "## Путешествия\n\nБилеты в музей.")
    record(tmp_path / "Guide.md", "## Экскурсии\nПутешествия на воздушном шаре.")
    with patch("second_brain.local_model.LocalModel.encode", side_effect=encode):
        app = Scenario(tmp_path)
        (hit,) = search(app, "/search balloon flights")
        assert "воздушном шаре" in hit.text
        assert "3 результата" in search(app, "/search travel")[0].text
        assert "3 результата" in search(app, "/search путешествия")[0].text


def test_one_ranked_message_hides_article_and_summary(tmp_path: Path) -> None:

    url = "https://example.invalid/snow?ice=1&lang=en"
    record(tmp_path / "Field.md", "Сильный снег в лесу.")
    record(
        tmp_path / "Roads.md",
        "Вчера снег article-marker",
        f"type: article\nurl: {url}\n",
    )
    record(tmp_path / "Old.md", "Вчера снег summary-marker", "type: summary\n")
    record(tmp_path / "Other.md", "Море и солнце")
    with patch("second_brain.embeddings.configured", return_value=Topics()):
        app = Scenario(tmp_path)
        (hit,) = search(app, "/search blizzard")
        assert "2 результата" in hit.text
        assert url in hit.text and "Сильный снег в лесу." in hit.text
        assert hit.entities and any(e.type == "bold" for e in hit.entities)
        assert not any(
            w in visible(hit)
            for w in ("article-marker", "summary-marker", "Море", "Открыть")
        )
        (link,) = search(app, "/search " + url)
        assert "Найдена ссылка" in link.text and url in link.text
        assert (
            "Открыть" not in visible(link)
            and "Читать" not in visible(link)
            and "article-marker" not in link.text
        )


def test_clear_semantic_leader_drops_distant_hits_but_keeps_exact_words(
    tmp_path: Path,
) -> None:
    record(tmp_path / "Replay.md", "The recorded clicks are replayed.")
    record(tmp_path / "Weak.md", "A browsing guide.")
    record(tmp_path / "Literal.md", "Полезно в браузере. A browsing guide.")
    with patch("second_brain.embeddings.configured", return_value=Topics()):
        app = Scenario(tmp_path)
        (hit,) = search(app, "/search в браузере")
        assert "Replay" in hit.text and "Literal" in hit.text
        assert "Weak" not in hit.text and "2 результата" in hit.text
        assert "Weak" in app.message("/search browsing", 400).text
