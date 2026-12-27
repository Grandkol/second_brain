import asyncio
import re
from pathlib import Path
from shutil import copytree
from urllib.parse import unquote

import pytest

from tests.integration.article_site import download, process, response
from tests.integration.scenario import Scenario
from tests.integration.test_task_article_images import IMAGES, PNG, picture, sample
from tests.integration.test_task_article_plans import URL, linked_plan, read
from tests.integration.test_task_privacy import Recognizer

pytestmark = pytest.mark.usefixtures("database")


def test_control_article_survives_restart_and_offline_copy(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    fast = Recognizer()
    app = Scenario(vault, fast=fast)
    before = app.message("/tasks", 1).text
    assert app.message(URL).text == "Ссылка принята"
    assert list(vault.rglob("*.md")) == [vault / "Сводки/Задачи.md"]
    app.restart()
    jpeg = sample("JPEG")
    html = """<head><meta name="author" content="Опыт">
    <meta property="og:site_name" content="Журнал">
    <meta property="article:published_time" content="2026-12-01"></head>
    <article><nav>Меню</nav><h1>Оптика</h1><p>Первый опыт.</p>
    <img src="a.png" alt="Луч"><h2>Results</h2>
    <ul><li>Завтра в 12 позвонить</li><li>Red light</li></ul>
    <div class="advertisement">Реклама<img src="/ad"></div>
    <blockquote>Для сравнения</blockquote>
    <table><tr><th>Цвет</th><th>нм</th></tr><tr><td>Red</td><td>650</td></tr></table>
    <figure><img src="../b.jpg" alt="Опыт"><figcaption>Figure 2</figcaption></figure>
    <pre><code>/task Завтра в 15 читать</code></pre>
    <p><a href="https://library.test/optics">Reference</a></p>
    <img src="./a.png" alt="Снова">
    <p>![[Включение]] ![фото](https://remote.test/) &lt;img src=x&gt;</p>
    <p>--- private: true ---</p><script>run()</script></article>"""

    def serve(request: str) -> bytes:
        path = request.split()[1]
        if "id=13&x=99" in path:
            return response(status=302, headers="Location: /page/final\r\n")
        if path == "/page/final":
            return response(html)
        if path == "/page/a.png":
            return picture(PNG)
        if path == "/b.jpg":
            return picture(jpeg, "jpeg")
        return response(status=404)

    requests = download(app, serve)
    assert len(requests) == 4
    assert "#" not in requests[0]
    receipt = app.messages[-1].text
    assert "Статья сохранена на сервере" in receipt and "Оптика.md" in receipt
    copy = copytree(vault, tmp_path / "desktop")
    (article,) = (copy / "02 Материалы/Статьи").glob("*.md")
    props = read(article)
    assert props["private"] is False and props["type"] == "article"
    assert (
        props["url"] == URL and props["final_url"] == "http://example.test/page/final"
    )
    assert props["title"] == "Оптика" and props["author"] == "Опыт"
    assert props["site"] == "Журнал" and props["published"] == "2026-12-01"
    body = str(props["body"])
    blocks = [
        "Первый опыт.",
        "![Луч]",
        "## Results",
        "- Завтра в 12 позвонить",
        "- Red light",
        "> Для сравнения",
        "| Цвет | нм |",
        "| Red | 650 |",
        "![Опыт]",
        "Figure 2",
        "```\n/task Завтра в 15 читать\n```",
        "[Reference](https://library.test/optics)",
        "![Снова]",
    ]
    positions = [body.index(block) for block in blocks]
    assert positions == sorted(positions)
    assert (
        body.count("![[") == 1
        and f"![[05 Конспекты/{props['id']}-v1]]" in body.splitlines()
    )
    assert all(
        fragment not in body
        for fragment in ("Меню", "Реклама", "run()", "<img", "![[Включение", "![фото]")
    )
    paths = [
        (article.parent / unquote(link)).resolve()
        for link in re.findall(r"!\[.*?\]\((.*?)\)", body)
    ]
    assert [path.read_bytes() for path in paths] == [PNG, jpeg, PNG]
    assert len(set(paths)) == 2
    assert set(paths) == {p for p in (copy / IMAGES).rglob("*") if p.is_file()}
    assert app.message("/tasks", 3).text == before
    assert not app.tick("2026-10-06T12:00Z") and not asyncio.run(process(app))
    assert not fast.calls


def test_no_dns_preview_or_ai_for_unconfirmed_and_private_inputs(
    tmp_path: Path,
) -> None:
    from unittest.mock import patch

    from aiogram.types import LinkPreviewOptions

    from tests.integration.test_task_article_plans import MESSAGE
    from tests.test_capture import OWNER, incoming

    fast = Recognizer()
    app = Scenario(tmp_path, fast=fast)
    app.message("/save_private", 1)
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError) as dns:
        app.feed(incoming(text=URL, chat={"id": OWNER, "type": "group"}))
        app.feed(
            incoming(
                text=URL,
                **{"from": {"id": OWNER + 1, "is_bot": False, "first_name": "Test"}},
            )
        )
        assert len(app.messages) == 1 and not list(tmp_path.rglob("*"))
        assert not asyncio.run(process(app))
        app.message(URL)
        assert asyncio.run(process(app))
        assert app.read()["type"] == "bookmark" and app.read()["private"] is True
        prompt = app.messages[-1]
        app.restart()
        assert not asyncio.run(process(app))
        app.click(prompt, "Оставить ссылку")
        assert not asyncio.run(process(app))
        plan = app.message(MESSAGE, 3)
        assert "Обычный" in plan.text and URL in plan.text
        app.click(plan, "Отмена")
        app.message("/private_on", 4)
        private = app.message(MESSAGE, 5)
        assert "🔒" in private.text and URL in private.text
        app.click(private, "Статья с комментарием")
        app.click(app.messages[-1], "Изменить план")
        app.click(app.messages[-1], "Текст и изображения")
        review = app.messages[-1]
        assert not asyncio.run(process(app))
        app.click(review, "Сохранить статью и задачу")
        (tmp_path / ".private").touch()
        assert asyncio.run(process(app))
        assert all(read(p)["private"] for p in tmp_path.rglob("*.md"))
        dns.assert_not_called()
    assert not fast.calls
    for message in app.messages:
        if "http" in message.text:
            assert isinstance(message.link_preview_options, LinkPreviewOptions)
            assert message.link_preview_options.is_disabled


def test_failed_download_and_retry_keep_diagnostics_clean(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    import logging

    from tests.test_capture import TOKEN

    caplog.set_level(logging.DEBUG)
    fast = Recognizer()
    app = Scenario(tmp_path, fast=fast)
    url = "http://source.test/privatemarker?key=querymarker#fragmentmarker"
    message = f"{url}\nМоя мысль — commentmarker\nПрочитать завтра вечером"
    app.click(linked_plan(app, message), "Сохранить статью и задачу")
    assert (
        len(download(app, lambda _: b"not-an-http-response secretmarker\r\n\r\n")) == 1
    )
    assert "Сохранена только ссылка" in app.messages[-1].text
    app.click(app.messages[-1], "Попробовать снова")
    html = "<article><h1>titlemarker</h1><p>bodymarker</p></article>"
    requests = download(app, lambda _: response(html))
    assert "Статья сохранена" in app.messages[-1].text
    (source,) = (tmp_path / "02 Материалы/Статьи").glob("*.md")
    assert "commentmarker" in source.read_text() and "bodymarker" in source.read_text()
    (request,) = requests
    assert "querymarker" in request and not fast.calls
    assert not any(
        key in request for key in ("Cookie:", "Authorization:", "commentmarker", TOKEN)
    )
    out, err = capsys.readouterr()
    diagnostics = caplog.text + out + err
    for marker in (
        "source.test",
        "privatemarker",
        "querymarker",
        "fragmentmarker",
        "commentmarker",
        "titlemarker",
        "bodymarker",
        "secretmarker",
        TOKEN,
    ):
        assert marker not in diagnostics


def test_existing_commands_forwards_and_voice_keep_links_as_text(
    tmp_path: Path,
) -> None:
    from io import BytesIO
    from unittest.mock import patch

    from aiogram import Bot

    from second_brain.voice import Speech
    from tests.integration.test_task_voice import AUDIO, speak
    from tests.test_capture import incoming

    vault = tmp_path / "server"
    vault.mkdir()
    phrase = "Идея для статьи http://example.test/paper"
    app = Scenario(vault, speech=Speech(tmp_path / "spool", lambda _: phrase))
    app.message("/task Завтра в 12:00 Позвонить", 1)
    app.message("/note Старая заметка", 2)
    old = {p: p.read_bytes() for p in (vault / "Inbox").glob("*.md")}
    assert len(old) == 2
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError) as dns:
        app.feed(
            incoming(
                text=URL,
                message_id=3,
                forward_origin={
                    "type": "hidden_user",
                    "sender_user_name": "Test",
                    "date": 1704067199,
                },
            )
        )
        assert "Пересылка принята" in app.messages[-1].text
        assert asyncio.run(process(app))
        for number, cmd in enumerate(("/note", "/task"), start=4):
            prompt = app.message(cmd, number)
            reply = incoming(
                message_id=100 + len(app.messages),
                text=prompt.text,
                **{"from": {"id": app.bot.id, "is_bot": True, "first_name": "Demo"}},
            ).message
            app.feed(
                incoming(
                    text="http://example.test/guide",
                    message_id=number + 10,
                    reply_to_message=reply,
                    date=app.sent,
                )
            )
        with patch.object(Bot, "download", return_value=BytesIO(AUDIO)):
            speak(app, 6)
        app.restart()
        assert not asyncio.run(process(app))
        dns.assert_not_called()
    assert all(path.read_bytes() == data for path, data in old.items())
    items = [read(path) for path in (vault / "Inbox").glob("*.md") if path not in old]
    assert len(items) == 3
    (post,) = (vault / "02 Материалы").rglob("*.md")
    assert read(post)["type"] == "forward" and "example.test" in post.read_text()
    assert {
        item.get("type", "note")
        for item in items
        if item["body"] == "http://example.test/guide"
    } == {"note", "task"}
    assert any(phrase in str(item["body"]) for item in items)
    (audio,) = vault.rglob("*.ogg")
    assert audio.read_bytes() == AUDIO
    (signal,) = app.tick("2026-10-06T09:00Z")
    assert "Позвонить" in signal.text


@pytest.mark.parametrize("hops", [5, 6])
def test_redirect_limit_is_independent_for_each_image(
    tmp_path: Path, hops: int
) -> None:
    app = Scenario(tmp_path)
    app.message("http://example.test/page/0")

    def serve(request: str) -> bytes:
        resource, index = request.split()[1].strip("/").split("/")
        if int(index) < (hops if resource == "photo" else 5):
            return response(
                status=302, headers=f"Location: /{resource}/{int(index) + 1}\r\n"
            )
        if resource == "page":
            return response(
                '<article>Текст<img src="/photo/0"><img src="/other/0"></article>'
            )
        return picture(PNG)

    requests = download(app, serve)
    assert len(requests) == 18 and not any("/6 " in req for req in requests)
    doc = app.read()
    assert doc["type"] == "article" and "Текст" in str(doc["body"])
    assert ("Иллюстрация пропущена" in str(doc["body"])) == (hops == 6)
    assert ("пропущены" in app.messages[-1].text) == (hops == 6)
    assert len(list(tmp_path.rglob("*.png"))) == (2 if hops == 5 else 1)


@pytest.mark.parametrize(
    ("reply", "seconds", "reason"),
    [
        (response(status=503), 0, "отказал"),
        (response("<article>Текст</article>"), 29.999, ""),
        (response("<article>Текст</article>"), 30, "Время"),
        (response("<article>Текст</article>"), 30.001, "Время"),
        (response('<form><input type="password"></form>'), 0, "вход"),
        (response("pdf").replace(b"text/html", b"application/pdf"), 0, "формата"),
        (response("<article></article>"), 0, "текст"),
    ],
    ids=["error", "in-time", "deadline", "late", "login", "format", "empty"],
)
def test_source_result_does_not_change_task_delivery(
    tmp_path: Path, reply: bytes, seconds: float, reason: str
) -> None:
    from unittest.mock import patch

    from tests.integration.article_site import site
    from tests.integration.test_task_article_plans import COMMENT

    app = Scenario(tmp_path)
    app.click(linked_plan(app), "Сохранить статью и задачу")
    elapsed = 0.0

    def serve(request: str) -> bytes:
        nonlocal elapsed
        elapsed = seconds
        return reply

    async def run() -> None:
        loop = asyncio.get_running_loop()
        async with site(serve) as requests:
            with patch.object(loop, "time", side_effect=lambda: 100.0 + elapsed):
                assert await process(app)
            assert len(requests) == 1

    asyncio.run(run())
    (source,) = (tmp_path / "02 Материалы/Статьи").glob("*.md")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    doc = read(source)
    assert doc["url"] == URL and COMMENT in str(doc["body"])
    assert read(task)["source_id"] == doc["id"]
    if reason:
        assert doc["type"] == "bookmark" and reason in str(doc["reason"])
        assert "Сохранена только ссылка" in app.messages[-1].text
        assert reason in app.messages[-1].text
    else:
        assert doc["type"] == "article" and "Текст" in str(doc["body"])
    app.restart()
    (signal,) = app.tick("2026-10-06T17:00Z")
    assert "Прочитать" in signal.text
    assert not app.tick("2026-10-06T17:01Z") and not asyncio.run(process(app))


def test_colliding_titles_keep_each_task_link_unambiguous(tmp_path: Path) -> None:
    folder = tmp_path / "02 Материалы/Статьи"
    folder.mkdir(parents=True)
    original = folder / "Опыт.md"
    original.write_text("До проверки")
    app = Scenario(tmp_path)
    urls = set()
    for number, title in enumerate(("Опыт", "Опыт", "ОПЫТ", "Опыт:*?|#"), 1):
        url = f"http://example.test/article/{number}"
        app.click(
            app.message(f"{url}\nПрочитать завтра", number), "Сохранить статью и задачу"
        )
        page = response(f"<article><h1>{title}</h1><p>Образец {number}</p></article>")

        def serve(request: str, data: bytes = page) -> bytes:
            return data

        assert len(download(app, serve)) == 1
        urls.add(url)
    names = {p.name.casefold() for p in folder.iterdir()}
    assert len(names) == 5 and original.read_text() == "До проверки"
    assert all(not set(":*?|#") & set(name) for name in names)
    linked = set()
    for path in (tmp_path / "04 Задачи").glob("*.md"):
        task = read(path)
        link = str(task["source_link"])
        assert link.startswith("[[02 Материалы/Статьи/") and link.endswith("]]")
        article = read(tmp_path / (link[2:-2] + ".md"))
        assert task["source_id"] == article["id"]
        linked.add(article["url"])
    assert linked == urls


def test_date_prompt_and_implicit_links_never_open_source(tmp_path: Path) -> None:
    from unittest.mock import patch

    from tests.integration.test_task_article_plans import answer
    from tests.test_capture import incoming

    app = Scenario(tmp_path)
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError) as dns:
        prompt = app.message("/task в 25:00 позвонить")
        assert "Уточните" in prompt.text
        answer(app, "http://example.test/guide", 3)
        assert "Уточните" in app.messages[-1].text
        assert not list(tmp_path.rglob("*.md"))
        app.click(app.messages[-1], "Отмена")
        app.feed(
            incoming(
                text="Справка",
                message_id=4,
                entities=[{"type": "text_link", "url": URL, "offset": 0, "length": 7}],
            )
        )
        app.message("example.test/guide", 5)
        app.feed(
            incoming(
                text=None,
                message_id=6,
                document={"file_id": "1", "file_unique_id": "2"},
                caption=URL,
            )
        )
        assert "Пересылка принята" in app.messages[-1].text
        assert asyncio.run(process(app))
        assert not asyncio.run(process(app))
        dns.assert_not_called()
    assert {read(p)["body"] for p in (tmp_path / "Inbox").glob("*.md")} == {
        "Справка",
        "example.test/guide",
    }
