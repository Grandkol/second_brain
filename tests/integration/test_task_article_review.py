import asyncio
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest

from tests.integration.article_site import download, process, response
from tests.integration.scenario import Scenario
from tests.integration.test_task_article_images import HTTP, IMAGES, illustrated
from tests.integration.test_task_article_plans import (
    COMMENT,
    MESSAGE,
    answer,
    linked_plan,
    read,
)
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database")


@pytest.mark.usefixtures("legacy_web_images")
def test_grant_tracks_article_image_directory(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    app.message(HTTP)
    assert not download(app, illustrated)
    app.click(app.messages[-1], "Текст и изображения")
    folder = tmp_path / IMAGES / UUID(str(app.read()["id"])).hex
    folder.mkdir(parents=True)
    (folder / ".private").touch()
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        assert asyncio.run(process(app))
    assert app.read()["type"] == "bookmark"
    app.click(app.messages[-1], "Только текст")
    assert len(download(app, illustrated)) == 1


def reply_with_link(app: Scenario) -> None:
    app.feed(
        incoming(
            text=HTTP, message_id=3, reply_to_message=incoming(message_id=2).message
        )
    )


@pytest.mark.parametrize("change", ["private-note", "missing-task"])
def test_reply_inherits_all_selected_results(tmp_path: Path, change: str) -> None:
    app = Scenario(tmp_path)
    app.click(app.message(MESSAGE), "Статья и отдельная заметка")
    app.click(app.messages[-1], "Сохранить статью, заметку и задачу")
    download(app, illustrated)
    (note,) = (tmp_path / "01 Заметки").glob("*.md")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    if change == "private-note":
        note.write_text(note.read_text().replace("private: false", "private: true"))
    else:
        task.unlink()
    reply_with_link(app)
    assert not download(app, illustrated)
    app.click(app.messages[-1], "Только текст")
    if change == "private-note":
        note.write_text(note.read_text() + "\nПравка")
    assert not download(app, illustrated)


def test_invalid_privacy_blocks_even_explicit_choice(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/note Источник")
    (source,) = tmp_path.rglob("*.md")
    source.write_text(source.read_text().replace("---\n", "---\nprivate: null\n", 1))
    reply_with_link(app)
    assert not download(app, illustrated)
    app.click(app.messages[-1], "Только текст")
    assert not download(app, illustrated)


def test_material_only_keeps_comment_in_article(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.click(app.message(MESSAGE), "Статья и отдельная заметка")
    review = app.messages[-1]
    app.click(review, "Только статья с комментарием")
    material = app.messages[-1]
    assert "Комментарий останется в статье" in material.text
    assert "Отдельной заметки и задачи не будет" in material.text
    app.click(review, "Сохранить статью, заметку и задачу")
    assert not asyncio.run(process(app)) and not list(tmp_path.rglob("*.md"))
    app.click(material, "Сохранить статью с комментарием")
    download(app, illustrated)
    assert COMMENT in str(app.read()["body"])


def test_edit_still_requires_one_task(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.click(linked_plan(app), "Изменить план")
    app.click(app.messages[-1], "Поручение")
    answer(app, "Прочитать и отправить отзыв", 3)
    assert "одно поручение" in app.messages[-1].text
    app.restart()
    answer(app, "Проверить отзыв завтра", 4)
    assert "Проверить отзыв завтра" in app.messages[-1].text
    assert COMMENT in app.messages[-1].text and not list(tmp_path.rglob("*.md"))


@pytest.mark.parametrize(
    "wording",
    ["Прочитать завтра главу", "Прочитать завтра вечером"],
    ids=["chapter", "evening"],
)
def test_original_request_survives_scheduling(tmp_path: Path, wording: str) -> None:
    app = Scenario(tmp_path)
    app.message(f"{HTTP}\n{wording}")
    download(app, illustrated)
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert wording in task.read_text()
    assert "Прочитать статью завтра главу" not in task.read_text()


def test_private_task_only_receipt_on_redelivery(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    app.click(app.message(MESSAGE), "Только задача со ссылкой")
    app.click(app.messages[-1], "Сохранить задачу со ссылкой")
    receipt = app.messages[-1].text
    assert "🔒" in receipt and "Задача сохранена" in receipt
    assert app.message(MESSAGE).text == receipt and app.read()["private"]


def test_optional_login_does_not_hide_public_article(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)
    html = "<nav hidden><form><input type=password></form></nav><article>Открытый текст</article>"
    download(app, lambda _: response(html))
    assert "Открытый текст" in str(app.read()["body"])


@pytest.mark.usefixtures("legacy_web_images")
def test_access_change_stops_first_download_with_private_partial_copy(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)

    def serve(request: str) -> bytes:
        if "/article " in request:
            return response(
                '<article>Описание<img src="/one"><img src="/two"></article>'
            )
        (tmp_path / ".private").touch()
        return illustrated(request)

    assert len(download(app, serve)) == 2
    assert app.read()["private"] and "Описание" in str(app.read()["body"])
    (image,) = tmp_path.rglob("*.png")
    assert (image.parent / ".private").exists()
    assert (
        "доступ" in app.messages[-1].text
        and "отдельный материал" in app.messages[-1].text
    )


@pytest.mark.parametrize("kind", ["single", "mixed", "extra"])
def test_url_entity_can_include_absolute_query_value(tmp_path: Path, kind: str) -> None:
    app = Scenario(tmp_path)
    url = f"{HTTP}?to=https://example.test/other#end"
    prefix = "Мысль 🔎\n" if kind == "mixed" else ""
    suffix = " https://example.test/extra" if kind == "extra" else ""
    app.feed(
        incoming(
            text=prefix + url + suffix,
            entities=[
                {
                    "type": "url",
                    "offset": len(prefix.encode("utf-16-le")) // 2,
                    "length": len(url),
                }
            ],
        )
    )
    prompt = app.messages[-1]
    if kind == "extra":
        assert "отдельно" in prompt.text and not asyncio.run(process(app))
        return
    if kind == "mixed":
        assert url in prompt.text and prefix.strip() in prompt.text
        app.click(prompt, "Сохранить статью")
    assert len(download(app, lambda _: response("<article>Текст</article>"))) == 1
    assert app.read()["url"] == url


@pytest.mark.parametrize(
    "selection",
    ["Сохранить статью и задачу", "Сохранить задачу со ссылкой"],
    ids=["linked", "standalone"],
)
def test_finish_article_series_setup(tmp_path: Path, selection: str) -> None:
    app = Scenario(tmp_path)
    app.now = app.sent = app.now.replace(hour=8)
    plan = app.message(f"{HTTP}\nКаждый день в 9 читать")
    app.click(plan, selection)
    if selection == "Сохранить статью и задачу":
        download(app, illustrated)
    result = app.messages[-1]
    assert "режим пропусков" in result.text and "ежедневно" in plan.text
    app.click(result, "Накопить все")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert read(task)["missed_policy"] == "all"


@pytest.mark.parametrize(
    "selection",
    ["Сохранить статью и задачу", "Сохранить задачу со ссылкой"],
    ids=["linked", "standalone"],
)
def test_article_event_overlap(tmp_path: Path, selection: str) -> None:
    app = Scenario(tmp_path)
    app.message("Завтра с 2 до 4 репетиция", 1)
    app.click(app.message(f"{HTTP}\nЗавтра 15:30–16:30 концерт"), selection)
    if selection == "Сохранить статью и задачу":
        download(app, illustrated)
    result = app.messages[-1]
    assert "Пересечение · 30 мин" in result.text
    app.click(result, "Оставить оба")
