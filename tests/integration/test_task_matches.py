import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.integration.article_site import download, process, response
from tests.integration.scenario import Scenario, visible

pytestmark = pytest.mark.usefixtures("database")

URL = "http://example.test/guide?id=1&id=2&utm_extra=x#section"
COPY = "Сохранить отдельную копию"


def test_repeated_url_is_found_offline_and_opened_without_writes(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    original = URL.replace(
        "id=2", "utm_medium=a&id=2&utm_term=x&utm_source=s&utm_campaign=c&utm_content=f"
    )
    app.message(original)
    assert (
        len(download(app, lambda _: response("<article>Запись автора</article>"))) == 1
    )
    assert app.read()["url"] == original
    (saved,) = tmp_path.rglob("*.md")
    renamed = saved.rename(saved.with_name("Глава.md"))
    before = renamed.read_bytes()
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        app.message(URL, 3)
        assert asyncio.run(process(app))
        choice = app.messages[-1]
        assert (
            "Совпадение" in choice.text
            and original in choice.text
            and URL in choice.text
        )
        assert COPY in visible(choice)
        app.restart()
        app.click(choice, "Ссылка и версии")
        assert (
            "Запись автора" not in app.messages[-1].text
            and original in app.messages[-1].text
        )
        app.click(choice, COPY)
        assert not asyncio.run(process(app))
    assert list(tmp_path.rglob("*.md")) == [renamed] and renamed.read_bytes() == before


def test_explicit_copy_is_once_and_next_input_selects_the_target(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_article_plans import read

    app = Scenario(tmp_path)
    app.message(URL)
    download(app, lambda _: response("<article><h1>Луна</h1>Первая</article>"))
    original = app.read()["id"]
    app.message(URL, 3)
    assert asyncio.run(process(app))
    question = app.messages[-1]
    app.click(question, COPY, sender=12345)
    app.click(question, COPY, group=True)
    assert not asyncio.run(process(app))
    app.click(question, COPY)
    app.click(question, COPY)
    app.restart()
    assert (
        len(download(app, lambda _: response("<article><h1>Небо</h1>Вторая</article>")))
        == 1
    )
    app.click(question, COPY)
    assert not asyncio.run(process(app))
    files = list(tmp_path.rglob("*.md"))
    assert (
        len(files) == 2 and len({read(file)["id"] for file in files} | {original}) == 2
    )
    app.message(URL, 4)
    assert asyncio.run(process(app))
    selection = app.messages[-1]
    assert "Ссылка и версии" not in visible(selection)
    app.click(selection, "Небо")
    app.click(app.messages[-1], "Ссылка и версии")
    assert "Вторая" not in app.messages[-1].text and URL in app.messages[-1].text


@pytest.mark.parametrize("difference", ["order", "replacement", "missing"])
@pytest.mark.usefixtures("legacy_web_images")
def test_same_text_different_addresses_and_image_order_are_reviewed_separately(
    tmp_path: Path,
    difference: str,
) -> None:
    from tests.integration.test_task_article_images import PNG, picture, sample

    app = Scenario(tmp_path)

    def serve(request: str) -> bytes:
        if "/orange " in request:
            return picture(sample("PNG"))
        if "/black " in request:
            return picture(PNG)
        if "/new " in request:
            return (
                response(status=404)
                if difference == "missing"
                else picture(sample("JPEG"), "jpeg")
            )
        a, b = ("orange", "black")
        if "/guide" not in request:
            a, b = ("black", "orange") if difference == "order" else ("orange", "new")
        return response(
            f'<article><h1>Заголовок</h1>Авторский текст<img src="/{a}"><img src="/{b}"></article>'
        )

    app.message(URL)
    assert len(download(app, serve)) == 3
    (saved,) = tmp_path.rglob("*.md")
    saved.write_text(saved.read_text() + "\n\n## Мой комментарий\n\nЛичная мысль")
    other = "http://example.test/other"
    app.message(other, 3)
    assert len(download(app, serve)) == 3
    choice = app.messages[-1]
    assert (
        URL in choice.text and other in choice.text and "Текст совпадает" in choice.text
    )
    reason = {
        "order": "порядок",
        "replacement": "Состав вложений отличается",
        "missing": "пропуски",
    }[difference]
    assert reason in choice.text and "Личная мысль" not in choice.text
    assert (
        list(tmp_path.rglob("*.md")) == [saved]
        and len(list(tmp_path.rglob("*.png"))) == 2
    )
    app.restart()
    app.click(choice, COPY)
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        assert asyncio.run(process(app))
        assert not asyncio.run(process(app))
    assert (
        len(list(tmp_path.rglob("*.md"))) == 2
        and len(list(tmp_path.rglob("*.png"))) == (4 if difference == "order" else 3)
        and len(list(tmp_path.rglob("*.jpg"))) == int(difference == "replacement")
    )


def test_channel_identity_precedes_transfer_but_one_photo_is_not_a_post(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_article_images import PNG
    from tests.integration.test_task_forwards import CHANNEL, transfer
    from tests.test_capture import incoming

    app = Scenario(tmp_path)
    origin = {**CHANNEL, "chat": {"type": "channel", "id": -100001, "title": "Автор"}}
    media = [
        {"file_id": "attachment", "file_unique_id": "shared", "width": 1, "height": 1}
    ]
    with patch.object(app.bot, "download", side_effect=transfer(PNG)) as telegram:
        for i in [2, 3, 4]:
            app.feed(
                incoming(
                    text=None,
                    message_id=i,
                    forward_origin={**origin, "message_id": 345 if i < 4 else 346},
                    photo=media,
                )
            )
            assert asyncio.run(process(app))
            if i == 3:
                assert telegram.call_count == 1
                choice = app.messages[-1]
                assert "публикаци" in choice.text and COPY in visible(choice)
                app.click(choice, "Открыть материал")
        assert telegram.call_count == 2 and len(list(tmp_path.rglob("*.md"))) == 2
        app.feed(
            incoming(
                text="Текст", message_id=5, forward_origin={**origin, "message_id": 347}
            )
        )
        assert asyncio.run(process(app))
        app.feed(
            incoming(
                text=None,
                caption="Текст",
                photo=media,
                message_id=6,
                forward_origin={**origin, "message_id": 348},
            )
        )
        assert asyncio.run(process(app))
        assert (
            "Текст совпадает" in app.messages[-1].text
            and "Состав вложений" in app.messages[-1].text
        )
        assert len(list(tmp_path.rglob("*.md"))) == 3


def test_equal_rows_keep_comment_and_task_on_selected_row_until_confirmation(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_article_plans import read

    app = Scenario(tmp_path)
    app.message(f"{URL}\n{URL}\nМоя мысль для проекта\nПрочитать завтра в 15:00")
    app.click(app.messages[-1], "Комментарий к 2")
    app.click(app.messages[-1], "Поручение к 2")
    app.click(app.messages[-1], "Сохранить выбранные")
    assert (
        len(download(app, lambda _: response("<article>Авторский текст</article>")))
        == 1
    )
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        assert asyncio.run(process(app))
        result = app.messages[-1]
        assert "1. Статья сохранена" in result.text and "2. Совпадение" in result.text
        app.click(result, "2. Выбрать действие")
        review = app.messages[-1]
        (saved,) = tmp_path.rglob("*.md")
        before = saved.read_bytes()
        assert "Моя мысль" not in saved.read_text()
        assert (
            "Моя мысль" in review.text
            and "06.10.2026 15:00" in review.text
            and saved.name in review.text
        )
        app.click(review, "Создать задачу")
        assert "Подтвердить привязку" in visible(app.messages[-1])
        app.click(review, "Добавить мысль")
        assert "Подтвердить привязку" in visible(app.messages[-1])
        app.click(review, "Ссылка и версии")
        assert saved.read_bytes() == before and not list(
            (tmp_path / "04 Задачи").glob("*.md")
        )
        app.restart()
        app.click(review, "Подтвердить привязку")
        app.click(review, "Подтвердить привязку")
        app.restart()
        assert asyncio.run(process(app))
        assert not asyncio.run(process(app))
        (task,) = (tmp_path / "04 Задачи").glob("*.md")
        assert (
            read(task)["source_id"] == read(saved)["id"]
            and read(task)["due"] == "2026-10-06T15:00"
        )
        assert (
            saved.read_text().count("Моя мысль") == 1
            and len(list(tmp_path.rglob("*.md"))) == 2
        )
        (signal,) = app.tick("2026-10-06T12:00Z")
        assert "Прочитать" in signal.text and not app.tick("2026-10-06T12:01Z")


def test_thought_and_reminder_from_matches_link_to_saved_article(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_article_plans import read
    from tests.test_capture import incoming

    app = Scenario(tmp_path)
    app.message(URL)
    download(
        app, lambda _: response("<article><h1>Сатурн</h1>Кольца планеты</article>")
    )
    (saved,) = tmp_path.rglob("*.md")
    before = saved.read_bytes()
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        app.message(URL, 3)
        assert asyncio.run(process(app))
        app.click(app.messages[-1], "Добавить мысль")
        app.click(app.messages[-1], "Отдельная заметка")
        question = incoming(
            message_id=100 + len(app.messages),
            text=app.messages[-1].text,
            **{"from": {"id": app.bot.id, "is_bot": True, "first_name": "Demo"}},
        ).message
        reply = incoming(
            text="Собственная мысль",
            date=app.now,
            message_id=4,
            reply_to_message=question,
        )
        app.restart()
        app.feed(reply)
        app.feed(reply)
        (thought,) = (tmp_path / "01 Заметки").glob("*.md")
        assert read(thought)["source_id"] == read(saved)["id"]
        app.message(URL, 5)
        assert asyncio.run(process(app))
        card = app.messages[-1]
        app.click(card, "Создать задачу")
        actions = app.messages[-1]
        assert saved.stem in actions.text
        app.restart()
        app.click(actions, "Завтра в 10:00")
        app.click(card, "Создать задачу")
        app.click(actions, "Завтра в 10:00")
        (task,) = (tmp_path / "04 Задачи").glob("*.md")
        assert (
            read(task)["source_id"] == read(saved)["id"]
            and saved.read_bytes() == before
        )


def test_replayed_input_and_old_actions_hide_restricted_candidates(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.message(URL)
    download(app, lambda _: response("<article><h1>ЛичныйМаркер</h1>Цитата</article>"))
    (saved,) = tmp_path.rglob("*.md")
    app.message(URL, 3)
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        assert asyncio.run(process(app))
        review = app.messages[-1]
        assert "ЛичныйМаркер" in review.text
        app.restart()
        app.message("/save_private", 4)
        assert COPY in visible(app.message(URL, 3))
        saved.write_text(saved.read_text().replace("private: false", "private: true"))
        start = len(app.messages)
        app.message(URL, 2)
        app.message(URL, 3)
        app.click(review, "Ссылка и версии")
        app.click(review, "Добавить мысль")
        app.click(review, "Создать задачу")
        app.click(review, COPY)
        assert "🔒" in app.message("/note Закрытая", 5).text
        assert not asyncio.run(process(app))
    app.message(URL, 6)
    assert len(download(app, lambda _: response("<article>Цитата</article>"))) == 1
    assert len(list((tmp_path / "02 Материалы").rglob("*.md"))) == 2
    for message in app.messages[start:]:
        assert not any(
            word in visible(message)
            for word in ("ЛичныйМаркер", "Совпадение", "Цитата", COPY)
        )


def test_concurrent_inputs_and_returning_offline_copy_prevent_second_publication(
    tmp_path: Path,
) -> None:
    from second_brain.articles import process_article
    from tests.integration.article_site import site
    from tests.integration.scenario import DB
    from tests.test_capture import OWNER, incoming

    app = Scenario(tmp_path)

    async def concurrent() -> None:
        with patch.object(app.bot.session, "make_request", side_effect=app.exchange):
            await asyncio.gather(
                *(
                    app.dispatcher.feed_update(
                        app.bot, incoming(text=URL, message_id=i, date=app.sent)
                    )
                    for i in [3, 4]
                )
            )
        async with site(
            lambda _: response("<article>Содержание</article>")
        ) as requests:
            with patch.object(
                app.bot.session, "make_request", side_effect=app.exchange
            ):
                await asyncio.gather(
                    *(
                        process_article(app.bot, OWNER, app.vault, DB, lambda: app.now)
                        for _ in range(2)
                    )
                )
                while await process_article(
                    app.bot, OWNER, app.vault, DB, lambda: app.now
                ):
                    pass
            assert len(requests) == 1

    asyncio.run(concurrent())
    assert sum("Совпадение" in msg.text for msg in app.messages) == 1
    (saved,) = tmp_path.rglob("*.md")
    original = saved.read_bytes()
    saved.unlink()
    app.message(URL, 5)

    def sync(request: str) -> bytes:
        saved.write_bytes(original)
        return response("<article>Новая редакция</article>")

    assert len(download(app, sync)) == 1
    assert "Совпадение" in app.messages[-1].text
    assert list(tmp_path.rglob("*.md")) == [saved] and saved.read_bytes() == original


def test_significant_url_parts_and_empty_bookmarks_stay_distinct(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_article_plans import read

    app = Scenario(tmp_path)
    urls = [
        URL,
        URL.replace("id=2", "id=3"),
        URL.replace("id=1&", ""),
        URL.replace("section", "part"),
        URL.replace("guide", "other"),
        URL.replace("utm_extra=x", "utm_extra=y"),
        URL.replace("id=1&id=2", "id=2&id=1"),
    ]
    for index, url in enumerate(urls, 2):
        app.message(url, index)
        assert len(download(app, lambda _: response(status=503))) == 1
        assert "Совпадение" not in app.messages[-1].text
    assert {read(path)["url"] for path in tmp_path.rglob("*.md")} == set(urls)


def test_unknown_original_requests_manual_review_and_link_resumes_once(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_article_plans import read
    from tests.integration.test_task_article_recovery import stop_after

    app = Scenario(tmp_path)
    app.message(URL)
    download(app, lambda _: response("<article>Исходный текст</article>"))
    (saved,) = tmp_path.rglob("*.md")
    saved.write_text(
        "".join(
            line
            for line in saved.read_text().splitlines(keepends=True)
            if not line.startswith("source_digest:")
        )
    )
    original = saved.read_bytes()
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        app.message(f"{URL}\nМоя мысль для проекта\nПрочитать завтра в 15:00", 3)
        app.click(app.messages[-1], "Статья и отдельная заметка")
        app.click(app.messages[-1], "Сохранить статью, заметку и задачу")
        assert asyncio.run(process(app))
        review = app.messages[-1]
        assert "вручную" in review.text and "Отдельная заметка" in review.text
        app.click(review, "Подтвердить привязку")
        with stop_after("Задача "):
            asyncio.run(process(app))
        app.restart()
        assert asyncio.run(process(app))
        app.click(review, "Подтвердить привязку")
        assert not asyncio.run(process(app))
    (note,) = (tmp_path / "01 Заметки").glob("*.md")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert read(note)["source_id"] == read(task)["source_id"] == read(saved)["id"]
    assert saved.read_bytes() == original and len(list(tmp_path.rglob("*.md"))) == 3
    assert len(app.tick("2026-10-06T12:00Z")) == 1


def test_private_match_does_not_follow_old_buttons_out_of_private_mode(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.message("/private_on", 1)
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        app.message(URL, 2)
        assert asyncio.run(process(app))
        app.message(URL, 3)
        assert asyncio.run(process(app))
        card = app.messages[-1]
        assert COPY in visible(card) and "🔒" in card.text
        app.message("/private_off", 4)
        start = len(app.messages)
        app.click(card, "Ссылка и версии")
        app.click(card, COPY)
        app.message(URL, 3)
        assert not asyncio.run(process(app))
        assert app.read()["private"]
        assert all(
            not any(term in visible(m) for term in (URL, "Совпадение", COPY))
            for m in app.messages[start:]
        )
