import asyncio
from pathlib import Path

import pytest

from tests.integration.article_site import download, process, response
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_article_images import HTTP
from tests.integration.test_task_article_plans import read

pytestmark = pytest.mark.usefixtures("database")

CHECK = "Проверить обновление"
SAVE = "Подтвердить обновление"
OLD = response("<article><h1>Планета</h1>Земля</article>")
NEW = response("<article><h1>Спутник</h1>Луна</article>")


@pytest.mark.usefixtures("legacy_web_images")
def test_article_update_summarizes_many_images(tmp_path: Path) -> None:
    from tests.integration.test_task_article_images import PNG, picture

    app = Scenario(tmp_path)
    app.message(HTTP)
    download(app, lambda _: response("<article>Описание</article>"))
    app.click(app.messages[-1], CHECK)
    images = "".join(f'<img src="/image{i}">' for i in range(76))
    page = response(f"<article>Описание{images}</article>")
    download(app, lambda r: page if "/article " in r else picture(PNG))
    preview = app.messages[-1]
    counts = "Изображения · добавлено 20, пропущено 56"
    assert preview.text == f"Обновить статью?\n\n{counts}"
    assert "Подробнее" in visible(preview) and "Далее" not in visible(preview)
    assert app.read()["version"] == 1
    app.click(preview, SAVE)
    assert app.messages[-1].text == f"Статья обновлена\n\n{counts}"
    app.click(preview, SAVE)
    assert app.messages[-1].text == f"Статья обновлена\n\n{counts}"
    assert read(next((tmp_path / "02 Материалы").rglob("*.md")))["version"] == 2


def test_article_update_distinguishes_links_and_line_endings(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)

    def page(address: str) -> bytes:
        return response(f'<article><a href="/{address}">Пример</a></article>')

    download(app, lambda _: page("previous"))
    (source,) = tmp_path.rglob("*.md")
    source.write_bytes(source.read_text().replace("\n", "\r\n").encode())
    app.click(app.messages[-1], CHECK)
    download(app, lambda _: page("next"))
    preview = app.messages[-1]
    assert preview.text == "Обновить статью?\n\nИзменения · ссылки"
    app.click(preview, SAVE)
    assert app.messages[-1].text == "Статья обновлена\n\nИзменения · ссылки"


def test_matching_source_compares_before_saving_one_new_version(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)
    download(app, lambda _: OLD)
    (source,) = tmp_path.rglob("*.md")
    before = source.read_bytes()
    app.message(HTTP, 3)
    assert asyncio.run(process(app))
    match = app.messages[-1]
    assert CHECK in visible(match)
    app.click(match, CHECK)
    assert len(download(app, lambda _: NEW)) == 1
    preview = app.messages[-1]
    assert preview.text == "Обновить статью?\n\nИзменения · текст, название"
    app.click(preview, "Подробнее")
    preview = app.messages[-1]
    assert all(text in preview.text for text in ("Земля", "Луна", "Планета", "Спутник"))
    assert source.read_bytes() == before
    app.restart()
    app.click(preview, SAVE)
    assert app.messages[-1].text == "Статья обновлена\n\nИзменения · текст, название"
    app.click(preview, SAVE)
    (archive,) = (tmp_path / "09 Архив").rglob("*.md")
    assert set(tmp_path.rglob("*.md")) == {archive, source}
    old, active = read(archive), read(source)
    assert old["id"] != active["id"] == old["source_id"]
    assert old["version"] == 1 and active["version"] == 2
    assert "Земля" in str(old["body"]) and "Луна" in str(active["body"])
    assert "summary_link" not in active and "05 Конспекты" not in str(active["body"])
    assert not asyncio.run(process(app))


@pytest.mark.usefixtures("legacy_web_images")
def test_review_changes_in_second_copy_and_keep_linked_task(tmp_path: Path) -> None:
    from shutil import copytree

    from tests.integration.test_task_article_images import PNG, picture, sample

    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    app.message(f"{HTTP}\nМоя мысль — Космос\nПрочитать завтра вечером")
    app.click(app.messages[-1], "Статья с комментарием")
    app.click(app.messages[-1], "Сохранить статью и задачу")

    def page(title: str = "Земля") -> bytes:
        return response(f'<article><h1>{title}</h1>Планета<img src="/file"></article>')

    download(app, lambda r: picture(PNG) if "/file " in r else page())
    card = app.messages[-1]
    (source,) = (vault / "02 Материалы").rglob("*.md")
    (task,) = (vault / "04 Задачи").rglob("*.md")
    before = task.read_bytes()
    copy = copytree(vault, tmp_path / "desktop") / source.relative_to(vault)
    original = source.read_bytes()
    for status in ("нет изменений", "не удалось", "отмена", "конфликт"):
        app.click(card, CHECK, query=status)

        def reply(r: str, status: str = status) -> bytes:
            return (
                response(status=503)
                if status == "не удалось"
                else picture(PNG if status == "нет изменений" else sample("PNG"))
                if "/file " in r
                else page()
            )

        download(app, reply)
        preview = app.messages[-1]
        assert source.read_bytes() == original
        if status == "отмена":
            assert "заменено 1" in preview.text and task.name not in preview.text
            app.click(preview, "Подробнее")
            preview = app.messages[-1]
            assert "заменено" in preview.text.lower() and "Задача" in preview.text
            app.click(preview, "Отмена")
            app.click(preview, SAVE)
        elif status == "конфликт":
            copy.write_text(
                copy.read_text().replace(
                    "source: telegram", "source: telegram\ncustom: 42"
                )
                + "\nМоя правка [[Проект]]"
            )
            source.write_bytes(copy.read_bytes())
            app.click(preview, SAVE)
            assert (
                "устарел" in app.messages[-1].text.lower()
                and source.read_bytes() == copy.read_bytes()
            )
            app.click(app.messages[-1], "Сравнить заново")
            assert "Есть ваши правки" in app.messages[-1].text
            app.click(app.messages[-1], "Подробнее")
            assert (
                "Моя правка" in app.messages[-1].text
                and "custom" in app.messages[-1].text
            )
            app.click(app.messages[-1], SAVE)
            break
        else:
            assert status in preview.text.lower()
        assert source.read_bytes() == original and len(list(vault.rglob("*.png"))) == 1
    assert task.read_bytes() == before
    assert read(source)["custom"] == 42 and read(source)["version"] == 2
    assert (
        "Космос" in source.read_text() and "Моя правка [[Проект]]" in source.read_text()
    )
    assert {file.read_bytes() for file in vault.rglob("*.png")} == {PNG, sample("PNG")}


@pytest.mark.usefixtures("legacy_web_images")
@pytest.mark.usefixtures("legacy_summaries")
def test_restore_and_follow_exact_citation_from_renamed_history_offline(
    tmp_path: Path,
) -> None:
    import re
    from unittest.mock import patch
    from urllib.parse import unquote

    from tests.integration.test_task_article_images import PNG, picture

    app = Scenario(tmp_path)
    app.message(HTTP)
    download(
        app,
        lambda r: (
            picture(PNG)
            if "/image " in r
            else response(
                '<article><p>Земля</p><p>Солнце</p><img src="/image"></article>'
            )
        ),
    )
    card = app.messages[-1]
    (source,) = tmp_path.rglob("*.md")
    summary = tmp_path / "05 Конспекты" / f"{read(source)['id']}-v1.md"
    summary.parent.mkdir()
    summary.write_text("Конспект Земли")
    app.click(card, "История версий")
    app.click(app.messages[-1], "Версия 1")
    citation = app.messages[-1]
    app.click(citation, "Цитата 1")
    assert "Земля" in app.messages[-1].text and "Солнце" not in app.messages[-1].text
    app.click(card, CHECK)
    download(app, lambda _: NEW)
    app.click(app.messages[-1], SAVE)
    (archive,) = (tmp_path / "09 Архив").rglob("v1.md")
    assert any("Конспект Земли" in f.read_text() for f in archive.parent.rglob("*.md"))
    archive = archive.rename(archive.with_name("Старая.md"))
    source = source.rename(tmp_path / "Новое имя.md")
    ignored = tmp_path / ".stversions"
    ignored.mkdir()
    (ignored / "copy.md").write_bytes(archive.read_bytes())
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        app.restart()
        app.click(citation, "Цитата 1")
        assert "Земля" in app.messages[-1].text
        app.click(card, "История версий")
        app.click(app.messages[-1], "Версия 1")
        app.click(app.messages[-1], "Восстановить")
        preview = app.messages[-1]
        assert "Луна" in preview.text and "Земля" in preview.text
        assert read(source)["version"] == 2
        app.click(preview, "Подтвердить восстановление")
        app.click(preview, "Подтвердить восстановление")
        assert read(source)["version"] == 3 and "Земля" in str(read(source)["body"])
        assert "Луна" in (archive.parent / "v2.md").read_text()
        for file in (source, archive):
            (link,) = re.findall(r"!\[\]\((.+?)\)", file.read_text())
            assert (file.parent / unquote(link)).read_bytes() == PNG
        archive.write_text(archive.read_text().replace("Земля", "Марс"))
        app.click(citation, "Цитата 1")
        assert (
            "утрачен" in app.messages[-1].text and "Марс" not in app.messages[-1].text
        )
        app.click(app.messages[-1], "Открыть версию")
        assert "Солнце" in app.messages[-1].text
        (archive.parent / ".private").touch()
        app.click(citation, "Цитата 1")
        assert "Солнце" not in app.messages[
            -1
        ].text and "Открыть версию" not in visible(app.messages[-1])


def test_late_album_part_is_reviewed_once_and_missing_retry_is_versioned(
    tmp_path: Path,
) -> None:
    from datetime import timedelta
    from unittest.mock import patch

    from tests.integration.test_task_albums import part, photo

    app = Scenario(tmp_path)
    with patch.object(app.bot, "download", side_effect=photo) as telegram:
        app.feed(part(4, "A", "Первый"))
        app.now += timedelta(seconds=3)
        assert asyncio.run(process(app))
        (file,) = tmp_path.rglob("*.md")
        before = file.read_bytes()
        app.feed(part(6, "A", "Отказ"))
        offer = app.messages[-1]
        assert "Отказ" in offer.text and "Сравнить дополнение" in visible(offer)
        app.click(offer, "Отмена")
        app.click(offer, "Сравнить дополнение")
        assert not asyncio.run(process(app))
        assert before == file.read_bytes()
        app.feed(part(5, "A", "Второй"))
        offer = app.messages[-1]
        app.restart()
        app.click(offer, "Сравнить дополнение")
        app.click(offer, "Сравнить дополнение")
        with patch.object(app.bot, "download", side_effect=OSError):
            assert asyncio.run(process(app))
        assert "Второй" in app.messages[-1].text
        app.click(app.messages[-1], "Добавить к альбому")
        assert read(file)["version"] == 2 and "Второй" in file.read_text()
        assert "Отказ" not in file.read_text() and "Пропущено" in file.read_text()
        app.click(app.messages[-1], "Повторить вложения")
        assert asyncio.run(process(app))
        app.click(app.messages[-1], "Добавить вложения")
        assert read(file)["version"] == 3 and "Пропущено" not in file.read_text()
        assert len(list((tmp_path / "09 Архив").rglob("*.md"))) == 2
        assert [call.args[0] for call in telegram.call_args_list] == ["4", "5"]
        app.feed(part(5, "A", "Второй"))
        assert not asyncio.run(process(app))


@pytest.mark.parametrize("stage", ["archive", "image", "markdown", "disk"])
@pytest.mark.usefixtures("legacy_web_images")
def test_restart_completes_confirmed_version_without_refetch(
    tmp_path: Path, stage: str
) -> None:
    from hashlib import sha256

    from tests.disk import fail_directory_sync
    from tests.integration.test_task_article_images import PNG, illustrated
    from tests.integration.test_task_article_recovery import stop_after

    app = Scenario(tmp_path)
    app.message(HTTP)
    download(app, lambda _: OLD)
    (source,) = tmp_path.rglob("*.md")
    card = app.messages[-1]
    app.click(card, CHECK)
    download(app, illustrated)
    preview = app.messages[-1]
    if stage == "disk":
        (tmp_path / "09 Архив").mkdir()
        with fail_directory_sync(tmp_path / "09 Архив", OSError()):
            app.click(preview, SAVE)
        assert "не подтвержден" in app.messages[-1].text.lower()
    elif stage == "markdown":
        with (
            fail_directory_sync(source.parent, asyncio.CancelledError()),
            pytest.raises(asyncio.CancelledError),
        ):
            app.click(preview, SAVE)
    else:
        with stop_after("v1.md" if stage == "archive" else sha256(PNG).hexdigest()):
            app.click(preview, SAVE)
    assert read(source)["version"] == (2 if stage == "markdown" else 1)
    app.restart()
    assert not download(app, illustrated)
    app.click(preview, SAVE)
    assert "Статья обновлена" in app.messages[-1].text
    assert not asyncio.run(process(app))
    assert read(source)["version"] == 2
    assert (
        len(list(tmp_path.rglob("*.md"))) == 2
        and len(list(tmp_path.rglob("*.png"))) == 1
    )


@pytest.mark.usefixtures("legacy_web_images")
def test_private_bookmark_needs_new_scope_and_old_review_cannot_reopen(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_article_images import illustrated

    app = Scenario(tmp_path)
    app.message("/private_on", 1)
    app.message(HTTP)
    assert not download(app, illustrated)
    card = app.messages[-1]
    identifier = app.read()["id"]
    app.click(card, CHECK)
    grant = app.messages[-1]
    assert "Только текст" in visible(grant) and not asyncio.run(process(app))
    app.click(grant, "Только текст")
    app.click(grant, "Только текст")
    assert len(download(app, illustrated)) == 1
    assert app.read()["type"] == "bookmark"
    app.click(app.messages[-1], SAVE)
    assert app.read()["id"] == identifier and app.read()["version"] == 1
    assert not list(tmp_path.rglob("*.png"))
    app.click(card, CHECK, query="second")
    app.click(app.messages[-1], "Текст и изображения")
    assert len(download(app, illustrated)) == 2
    preview = app.messages[-1]
    assert "текст и изображения" in preview.text
    app.message("/private_off", 3)
    app.click(preview, SAVE)
    assert app.read()["version"] == 1 and "Описание" not in app.messages[-1].text
    app.message("/private_on", 4)
    app.click(preview, SAVE)
    assert app.read()["version"] == 1
    app.click(card, CHECK, query="fresh")
    app.click(app.messages[-1], "Текст и изображения")
    assert len(download(app, illustrated)) == 2
    app.click(app.messages[-1], SAVE)
    (archive,) = (tmp_path / "09 Архив").rglob("*.md")
    (asset,) = tmp_path.rglob("*.png")
    assert read(archive)["private"] is True and (asset.parent / ".private").exists()
    assert app.messages[-1].text.startswith("🔒")
    app.click(app.messages[-1], "История версий")
    history = app.messages[-1]
    app.message("/private_off", 5)
    app.click(history, "Версия 1")
    assert "Описание" not in app.messages[-1].text and "Восстановить" not in visible(
        app.messages[-1]
    )


@pytest.mark.usefixtures("legacy_web_images")
def test_review_all_pages_and_recheck_after_attachment_loss(tmp_path: Path) -> None:
    from tests.integration.test_task_article_images import PNG, illustrated

    app = Scenario(tmp_path)
    app.message(HTTP)
    download(app, illustrated)
    card = app.messages[-1]
    (source,) = tmp_path.rglob("*.md")
    (asset,) = tmp_path.rglob("*.png")
    app.click(card, CHECK)
    download(
        app, lambda _: response("<article>" + "☀" * 3500 + "МеткаОбновления</article>")
    )
    assert "МеткаОбновления" not in app.messages[-1].text
    app.click(app.messages[-1], "Подробнее")
    page = app.messages[-1]
    assert len(page.text) <= 4096 and "Далее" in visible(page)
    app.click(page, "Далее")
    preview = app.messages[-1]
    assert "МеткаОбновления" in preview.text
    asset.unlink()
    app.click(preview, SAVE)
    asset.write_bytes(PNG)
    app.click(preview, SAVE)
    assert read(source)["version"] == 1 and not (tmp_path / "09 Архив").exists()
    app.click(card, CHECK, query="fresh")
    download(app, lambda _: NEW)
    preview = app.messages[-1]
    (source.parent / ".private").touch()
    app.click(preview, SAVE)
    assert "Луна" not in app.messages[-1].text
    (source.parent / ".private").unlink()
    app.click(preview, SAVE)
    assert read(source)["version"] == 1


def test_match_update_keeps_plan_for_explicit_link_and_rejects_replayed_check(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)
    download(app, lambda _: OLD)
    (source,) = tmp_path.rglob("*.md")
    app.message(f"{HTTP}\nМоя мысль — Звезда\nПрочитать завтра в 15:00", 3)
    app.click(app.messages[-1], "Статья с комментарием")
    app.click(app.messages[-1], "Сохранить статью и задачу")
    assert asyncio.run(process(app))
    match = app.messages[-1]
    app.click(match, CHECK)
    download(app, lambda _: NEW)
    preview = app.messages[-1]
    app.click(match, CHECK)
    assert not asyncio.run(process(app))
    app.click(preview, SAVE)
    assert read(source)["version"] == 2 and "Звезда" not in source.read_text()
    link = app.messages[-1]
    assert "Звезда" in link.text and "Прочитать" in link.text
    app.click(link, "Подтвердить привязку")
    assert asyncio.run(process(app))
    app.click(preview, SAVE)
    assert not asyncio.run(process(app))
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert (
        read(task)["source_id"] == read(source)["id"]
        and source.read_text().count("Звезда") == 1
    )


def test_replayed_check_cannot_refetch_or_publish_over_newer_review(
    tmp_path: Path,
) -> None:
    from unittest.mock import patch

    app = Scenario(tmp_path)
    app.message(HTTP)
    download(app, lambda _: OLD)
    card = app.messages[-1]
    app.click(card, CHECK, query="first")
    download(app, lambda _: NEW)
    first = app.messages[-1]
    app.restart()
    app.click(card, CHECK, query="first")
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        assert not asyncio.run(process(app))
    app.click(card, CHECK, query="next")
    download(app, lambda _: response("<article>Солнце</article>"))
    second = app.messages[-1]
    app.click(first, SAVE)
    assert app.read()["version"] == 1
    app.click(second, SAVE)
    (source,) = (tmp_path / "02 Материалы").rglob("*.md")
    assert read(source)["version"] == 2 and "Солнце" in source.read_text()


def test_report_recounts_updated_bookmark_and_opens_history_without_another_total(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_bulk import menu

    app = Scenario(tmp_path)
    app.click(menu(app), "Начать сбор")
    active = app.messages[-1]
    app.message(HTTP, 3)
    download(app, lambda _: response(status=503))
    app.message(HTTP, 4)
    assert asyncio.run(process(app))
    match = app.messages[-1]
    app.click(active, "Завершить сбор")
    report = app.messages[-1]
    assert "Нужен выбор — 1" in report.text
    app.click(match, CHECK)
    download(app, lambda _: OLD)
    app.click(app.messages[-1], SAVE)
    app.click(report, "Открыть материалы")
    details = app.messages[-1]
    assert (
        details.text.count("Сохранено") == 2
        and "Закладка ·" not in details.text
        and "Неполная запись" not in details.text
    )
    app.click(details, "2. Открыть материал")
    assert "История версий" in visible(app.messages[-1]) and CHECK in visible(
        app.messages[-1]
    )
    app.restart()
    assert sum("Сбор завершён" in m.text for m in app.messages) == 1


@pytest.mark.usefixtures("legacy_summaries")
def test_changed_summary_or_missing_archive_blocks_restore_and_shows_citations(
    tmp_path: Path,
) -> None:
    from uuid import uuid4

    app = Scenario(tmp_path)
    app.message(HTTP)
    download(app, lambda _: OLD)
    card = app.messages[-1]
    (source,) = tmp_path.rglob("*.md")
    key = read(source)["id"]
    summary = tmp_path / "05 Конспекты" / f"{key}-v1.md"
    summary.parent.mkdir()
    summary.write_text(
        f"---\nid: {uuid4()}\nsource_id: {key}\nversion: 1\n---\nЦитата о Земле"
    )
    app.click(card, CHECK)
    download(app, lambda _: NEW)
    app.click(app.messages[-1], "Подробнее")
    preview = app.messages[-1]
    assert "Цитаты" in preview.text and "Конспект" in preview.text
    summary.write_text(summary.read_text() + "\nДополнение")
    app.click(preview, SAVE)
    assert read(source)["version"] == 1
    app.click(app.messages[-1], "Сравнить заново")
    app.click(app.messages[-1], SAVE)
    (archived_summary,) = (tmp_path / "09 Архив").rglob("summary-v1.md")
    (archive,) = (tmp_path / "09 Архив").rglob("v1.md")
    archived_summary.unlink()
    app.click(card, "История версий")
    history = app.messages[-1]
    assert "недоступные" in history.text
    app.click(history, "Версия 1")
    app.click(app.messages[-1], "Восстановить")
    assert "Подтвердить восстановление" not in visible(app.messages[-1])
    archive.unlink()
    app.click(history, "Версия 1")
    assert "недоступна" in app.messages[-1].text
    assert read(source)["version"] == 2


def test_private_late_addition_remains_available_after_enabling_private_mode(
    tmp_path: Path,
) -> None:
    from datetime import timedelta
    from unittest.mock import patch

    from tests.integration.test_task_albums import part, photo

    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    with patch.object(app.bot, "download", side_effect=photo):
        app.feed(part(4, "A", "Первый"))
        app.now += timedelta(seconds=3)
        assert asyncio.run(process(app))
        app.feed(part(5, "A", "Маркер"))
        offer = app.messages[-1]
        assert "Маркер" not in offer.text and "🔒" in offer.text
        app.click(offer, "Сравнить дополнение")
        assert not asyncio.run(process(app))
        app.message("/private_on", 6)
        app.click(offer, "Сравнить дополнение")
        assert asyncio.run(process(app))
        assert "Маркер" in app.messages[-1].text
        app.click(app.messages[-1], "Добавить к альбому")
        (source,) = (tmp_path / "02 Материалы").rglob("*.md")
        assert "Маркер" in source.read_text() and read(source)["version"] == 2
        (archive,) = (tmp_path / "09 Архив").rglob("*.md")
        assert (
            read(archive)["private"] is True and (archive.parent / ".private").exists()
        )


def test_switch_to_copy_supersedes_queued_update_before_network(tmp_path: Path) -> None:
    from unittest.mock import patch

    app = Scenario(tmp_path)
    app.message(HTTP)
    download(app, lambda _: OLD)
    (source,) = tmp_path.rglob("*.md")
    app.message(HTTP, 3)
    assert asyncio.run(process(app))
    match = app.messages[-1]
    app.click(match, CHECK)
    app.click(match, "Сохранить отдельную копию")
    assert len(download(app, lambda _: NEW)) == 1
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        assert not asyncio.run(process(app))
    assert read(source)["version"] == 1 and len(list(tmp_path.rglob("*.md"))) == 2
