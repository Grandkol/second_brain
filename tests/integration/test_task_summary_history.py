from pathlib import Path
from shutil import copytree
from typing import Any

import pytest

from tests.integration.article_site import download, response
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_article_plans import linked_plan, read
from tests.integration.test_task_summaries import FACT, PAGE, Analyst, analyze
from tests.integration.test_task_versions import CHECK, SAVE

pytestmark = pytest.mark.usefixtures("database", "offline_ai", "legacy_summaries")

NEW = FACT.replace("12", "9")
EDIT = "Моя оценка [[Проект]]"


class Editions(Analyst):
    def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
        return {
            "claims": [
                {"block": k, "text": v} for k, v in blocks.items() if v in (FACT, NEW)
            ]
        }


def test_compare_and_carry_edits_only_after_current_confirmation(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    model = Editions()
    app = Scenario(vault, provider=model.provider)
    app.click(linked_plan(app), "Сохранить статью и задачу")
    download(app, lambda _: PAGE)
    saved = app.messages[-1]
    (task,) = (vault / "04 Задачи").rglob("*.md")
    task_before = task.read_bytes()
    assert analyze(app)
    (summary,) = (vault / "05 Конспекты").glob("*.md")
    desktop = copytree(vault, tmp_path / "desktop")
    copy = desktop / summary.relative_to(vault)
    copy.write_text(
        copy.read_text().replace("type: summary", "type: summary\ncustom: 42")
        + "\n\n"
        + EDIT
    )
    summary.write_bytes(copy.read_bytes())
    app.click(saved, CHECK)
    download(app, lambda _: response(f"<article><p>{NEW}</p></article>"))
    app.click(app.messages[-1], SAVE)
    assert analyze(app)
    card = app.messages[-1]
    assert NEW in card.text and "Сравнить" in visible(card)
    assert list(summary.parent.glob("*.md")) == [summary]
    app.click(card, "Сравнить")
    preview = app.messages[-1]
    for part in (
        "Прежний AI",
        "Моя редакция",
        "Предложение",
        FACT,
        NEW,
        EDIT,
        "12",
        "9",
        "Цитаты",
        "Числа",
        "+",
        "-",
    ):
        assert part in preview.text
    app.restart()
    app.click(preview, "Объединить")
    (updated,) = summary.parent.glob("*-v2.md")
    assert NEW in updated.read_text() and EDIT in updated.read_text()
    assert read(updated)["custom"] == 42
    assert (
        summary.read_bytes() == copy.read_bytes() and task.read_bytes() == task_before
    )
    assert len(model.inputs) == 2 and all(EDIT not in body for body in model.inputs)
    assert not analyze(app)


def test_summary_citations_reopen_from_markdown_after_restore(tmp_path: Path) -> None:
    from tests.integration.test_task_summaries import article

    model = Editions()
    app = Scenario(tmp_path, provider=model.provider)
    article(app)
    saved = app.messages[-1]
    assert analyze(app)
    first = app.messages[-1]
    app.click(saved, CHECK)
    download(app, lambda _: response(f"<article><p>{NEW}</p></article>"))
    app.click(app.messages[-1], SAVE)
    assert analyze(app)
    second = app.messages[-1]
    (source,) = (tmp_path / "02 Материалы").rglob("*.md")
    source = source.rename(tmp_path / "Измерения.md")
    (archive,) = (tmp_path / "09 Архив").rglob("v1.md")
    archive = archive.rename(archive.with_name("Первая.md"))
    app.click(first, "Показать фрагмент")
    assert FACT in app.messages[-1].text and NEW not in app.messages[-1].text
    app.click(saved, "История версий")
    app.click(app.messages[-1], "Версия 1")
    app.click(app.messages[-1], "Восстановить")
    app.click(app.messages[-1], "Подтвердить восстановление")
    assert read(source)["version"] == 3 and not analyze(app)
    app.provider = None
    app.restart()
    for version, card, claim in [(1, first, FACT), (2, second, NEW)]:
        app.click(card, "Показать фрагмент")
        assert (
            claim in app.messages[-1].text
            and f"Версия {version}" in app.messages[-1].text
        )
        app.click(saved, "История версий")
        app.click(app.messages[-1], f"Версия {version}")
        app.click(app.messages[-1], "Из конспекта 1")
        assert claim in app.messages[-1].text
    archive.write_text(archive.read_text().replace(FACT, "Другой факт."))
    app.click(first, "Показать фрагмент")
    assert "утрачен" in app.messages[-1].text and FACT not in app.messages[-1].text
    app.click(app.messages[-1], "Открыть версию")
    assert "Другой факт." in app.messages[-1].text
    (archive.parent / ".private").touch()
    app.click(second, "Показать фрагмент")
    assert NEW not in app.messages[-1].text and "Открыть версию" not in visible(
        app.messages[-1]
    )
    assert len(model.inputs) == 2


def test_regenerate_requires_one_priced_request_and_fresh_review(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_summaries import article

    class Revision(Analyst):
        def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
            return {
                **super().answer(blocks),
                "interpretation": "Можно расширить выборку."
                if len(self.inputs) == 1
                else "Есть смысл повторить опыт.",
            }

    model = Revision()
    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault, provider=model.provider)
    article(app)
    saved = app.messages[-1]
    assert analyze(app)
    (summary,) = (vault / "05 Конспекты").glob("*.md")
    (source,) = (vault / "02 Материалы").rglob("*.md")
    identity = read(summary)["id"]
    copy = copytree(vault, tmp_path / "desktop") / summary.relative_to(vault)
    copy.write_text(copy.read_text() + "\n\n" + EDIT)
    summary.write_bytes(copy.read_bytes())
    app.click(saved, "Конспект")
    card = app.messages[-1]
    assert FACT in card.text and "Создать заново" in visible(card)
    app.click(card, "Создать заново")
    quote = app.messages[-1]
    assert "$0,02" in quote.text and not analyze(app) and len(model.inputs) == 1
    app.click(quote, "Подтвердить повтор")
    app.click(quote, "Подтвердить повтор")
    assert analyze(app)
    proposed = app.messages[-1]
    app.click(proposed, "Сравнить")
    preview = app.messages[-1]
    assert "Можно расширить" in preview.text and "повторить опыт" in preview.text
    assert "Объединить" in visible(preview)
    copy.write_text(
        copy.read_text().replace("Можно расширить выборку.", "Моё мнение.")
        + "\n\nНовая правка"
    )
    summary.write_bytes(copy.read_bytes())
    source = source.rename(vault / "Новое имя.md")
    app.restart()
    app.click(preview, "Объединить")
    assert (
        "устарело" in app.messages[-1].text
        and summary.read_bytes() == copy.read_bytes()
    )
    app.click(app.messages[-1], "Сравнить заново")
    conflict = app.messages[-1]
    assert (
        "Конфликт" in conflict.text
        and "Моё мнение." in conflict.text
        and "Объединить" not in visible(conflict)
    )
    app.click(conflict, "Отмена")
    app.click(conflict, "Сохранить оба")
    assert summary.read_bytes() == copy.read_bytes()
    app.click(proposed, "Сравнить")
    app.click(app.messages[-1], "Сохранить оба")
    assert (
        "повторить опыт" in summary.read_text() and "Моё мнение." in summary.read_text()
    )
    assert read(summary)["id"] == identity and source.stem in str(
        read(summary)["source_link"]
    )
    assert len(model.inputs) == 2 and not analyze(app) and EDIT not in model.inputs[-1]


@pytest.mark.parametrize(
    "event", ["race", "symlink", "collision", "disk", "interrupted", "privacy"]
)
def test_finish_review_without_losing_owner_file_or_paying_again(
    tmp_path: Path, event: str
) -> None:
    import asyncio
    import os
    from unittest.mock import patch

    from tests.disk import fail_directory_sync
    from tests.integration.test_task_summaries import article, queue

    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    article(app)
    assert analyze(app)
    (summary,) = (tmp_path / "05 Конспекты").glob("*.md")
    summary.write_text(summary.read_text() + "\n\n" + EDIT)
    app.click(app.messages[-1], "Создать заново")
    app.click(app.messages[-1], "Подтвердить повтор")
    assert analyze(app)
    proposal = app.messages[-1]
    app.click(proposal, "Сравнить")
    preview = app.messages[-1]
    before = summary.read_bytes()
    if event == "interrupted":
        with (
            fail_directory_sync(summary.parent, asyncio.CancelledError()),
            pytest.raises(asyncio.CancelledError),
        ):
            app.click(preview, "Объединить")
        app.restart()
        queue(app)
        app.click(app.messages[-1], "Открыть конспект 1")
    elif event in ("race", "disk"):
        sync = os.fsync

        def fail(fd: int) -> None:
            if event == "disk":
                raise OSError("private-error-marker")
            summary.write_bytes(before + b"\nEditor")
            sync(fd)

        with patch("os.fsync", fail):
            app.click(preview, "Объединить")
        assert "private-error-marker" not in app.messages[-1].text
        if event == "race":
            assert summary.read_bytes() == before + b"\nEditor"
            app.click(app.messages[-1], "Сравнить заново")
            assert "Editor" in app.messages[-1].text
            app.click(app.messages[-1], "Объединить")
            assert "Editor" in summary.read_text() and len(model.inputs) == 2
            return
        assert summary.read_bytes() == before
    else:
        if event == "collision":
            summary.with_name(summary.name.upper()).write_text("Другой файл")
        elif event == "symlink":
            target = summary.rename(tmp_path / "target")
            summary.symlink_to(target)
        else:
            (summary.parent / ".private").touch()
        app.click(preview, "Объединить")
        app.click(proposal, "Сравнить")
        assert EDIT not in app.messages[-1].text and FACT not in app.messages[-1].text
        assert summary.read_bytes() == before and len(model.inputs) == 2
        return
    retry = app.messages[-1]
    app.restart()
    app.click(retry, "Завершить запись")
    assert "сохранён" in app.messages[-1].text and EDIT in summary.read_text()
    assert len(model.inputs) == 2 and not analyze(app)


def test_missing_base_preserves_both_texts_and_rechecks_archive(tmp_path: Path) -> None:
    from tests.integration.test_task_summaries import article

    app = Scenario(tmp_path)
    article(app)
    saved = app.messages[-1]
    summary = tmp_path / "05 Конспекты" / f"{app.read()['id']}-v1.md"
    summary.parent.mkdir()
    summary.write_text(EDIT)
    model = Editions()
    app.provider = model.provider
    app.restart()
    app.click(saved, CHECK)
    download(app, lambda _: response(f"<article><p>{NEW}</p></article>"))
    app.click(app.messages[-1], SAVE)
    assert analyze(app)
    proposal = app.messages[-1]
    app.click(proposal, "Сравнить")
    preview = app.messages[-1]
    assert "Нет базы" in preview.text and EDIT in preview.text and NEW in preview.text
    assert "Объединить" not in visible(preview)
    (archive,) = (tmp_path / "09 Архив").rglob("v1.md")
    marker = archive.parent / ".private"
    marker.touch()
    app.click(preview, "Сохранить оба")
    assert list(summary.parent.glob("*.md")) == [summary]
    app.click(proposal, "Сравнить")
    assert EDIT not in app.messages[-1].text
    marker.unlink()
    app.click(proposal, "Сравнить")
    app.click(app.messages[-1], "Сохранить оба")
    (updated,) = summary.parent.glob("*-v2.md")
    assert EDIT in updated.read_text() and NEW in updated.read_text()
    assert (
        summary.read_text() == EDIT
        and len(model.inputs) == 1
        and EDIT not in model.inputs[0]
    )


def test_regeneration_preserves_prior_evidence_for_same_edition(tmp_path: Path) -> None:
    from tests.integration.test_task_summaries import LIMIT, article

    class Alternate(Analyst):
        def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
            claim = FACT if len(self.inputs) == 1 else LIMIT
            return {
                "claims": [
                    {"block": k, "text": v} for k, v in blocks.items() if v == claim
                ]
            }

    model = Alternate()
    app = Scenario(tmp_path, provider=model.provider)
    article(app)
    assert analyze(app)
    first = app.messages[-1]
    app.click(first, "Создать заново")
    app.click(app.messages[-1], "Подтвердить повтор")
    assert analyze(app)
    app.click(app.messages[-1], "Сравнить")
    app.click(app.messages[-1], "Объединить")
    app.click(app.messages[-1], "К карточке")
    second = app.messages[-1]
    app.restart()
    for card, expected, other in [(first, FACT, LIMIT), (second, LIMIT, FACT)]:
        app.click(card, "Показать фрагмент")
        assert expected in app.messages[-1].text and other not in app.messages[-1].text
    assert len(model.inputs) == 2 and not analyze(app)


@pytest.mark.parametrize("target", ["summary", "source"])
def test_utf8_bom_cannot_hide_privacy_from_old_summary_buttons(
    tmp_path: Path, target: str
) -> None:
    from tests.integration.test_task_summaries import article, queue

    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    article(app)
    assert analyze(app)
    card = app.messages[-1]
    app.click(card, "Создать заново")
    quote = app.messages[-1]
    folder = "05 Конспекты" if target == "summary" else "02 Материалы"
    (file,) = (tmp_path / folder).rglob("*.md")
    public = file.read_text()
    file.write_text(public, encoding="utf-8-sig", newline="\r\n")
    app.click(card, "Читать конспект")
    assert FACT in app.messages[-1].text
    private = (
        public.replace("private: false", "private: true")
        if target == "source"
        else public.replace("---\n", "---\nprivate: true\n", 1)
    )
    assert "private: true" in private
    file.write_text(private, encoding="utf-8-sig", newline="\r\n")
    app.restart()
    for label in ("Читать конспект", "Показать фрагмент", "Оценить", "Создать заново"):
        app.click(card, label)
        assert FACT not in app.messages[-1].text
        assert "Полезно" not in visible(
            app.messages[-1]
        ) and "Подтвердить повтор" not in visible(app.messages[-1])
    app.click(quote, "Подтвердить повтор")
    queue(app)
    assert "Открыть конспект" not in visible(app.messages[-1])
    assert not analyze(app) and len(model.inputs) == 1
