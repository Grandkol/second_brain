import asyncio
import gzip
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest

from tests.integration.article_site import download, process, response, site
from tests.integration.scenario import Scenario, visible
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database")

URL = "https://example.test/статья_(1)?id=13&x=secret#глава"


def test_link_receipt_survives_restart(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    assert app.message(f"({URL}).").text == "Ссылка принята"
    app.restart()
    assert app.message(f"({URL}).").text == "Ссылка принята"
    assert not list(tmp_path.rglob("*.md"))


def work(app: Scenario) -> bool:
    return asyncio.run(process(app))


def test_private_link_never_contacts_source(tmp_path: Path) -> None:

    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    with patch("aiohttp.ClientSession.get", side_effect=AssertionError):
        assert app.message(URL).text == "Ссылка принята"
        app.restart()
        assert work(app)
        assert not work(app)
        receipt = app.messages[-1].text
        assert "Сохранена только ссылка" in receipt and "🔒" in receipt
        assert app.message(URL).text == receipt
    (file,) = (tmp_path / "02 Материалы/Статьи").glob("*.md")
    assert file.name in receipt and "secret" not in file.name
    assert app.read()["private"] is True and app.read()["url"] == URL
    assert app.read()["type"] == "bookmark"
    assert "🔒" not in app.message("/note Новая", 3).text


def test_public_article_is_readable_without_remote_resources(tmp_path: Path) -> None:

    app = Scenario(tmp_path)
    url = URL.replace("https:", "http:")
    app.message(url)
    html = """<head><meta name="author" content="Автор"><meta property="og:site_name" content="Журнал">
        <meta property="article:published_time" content="2025-01-01"></head>
        <body><nav>Меню</nav><article><h1>Статья</h1><p>Первый.</p>
        <div class="advertisement">Реклама</div><h2>Раздел</h2>
        <ul><li>Завтра позвонить</li></ul><blockquote>Цитата</blockquote>
        <table><tr><th>Тема</th><th>Дата</th></tr><tr><td>А</td><td>Б</td></tr></table>
        <pre><code>print("привет")</code></pre><p><a href="/reference">Источник</a></p>
        <p>![[Включение]] ![фото](http://foreign.test) &lt;img src=x&gt; <code>код</code></p>
        <script>bad()</script></article></body>"""
    requests = download(
        app,
        lambda req: (
            response(html)
            if "/final " in req
            else response(status=302, headers="Location: /final\r\n")
        ),
    )
    assert len(requests) == 2
    assert "secret" in requests[0] and "#" not in requests[0]
    assert "Статья сохранена на сервере" in app.messages[-1].text
    file = tmp_path / "02 Материалы/Статьи/Статья.md"
    assert file.exists() and file.name in app.messages[-1].text
    props = app.read()
    assert (
        UUID(str(props["id"])) and props["version"] == 1 and props["type"] == "article"
    )
    assert props["url"] == url and props["final_url"] == "http://example.test/final"
    assert (
        props["author"] == "Автор"
        and props["site"] == "Журнал"
        and props["published"] == "2025-01-01"
    )
    assert str(props["id"]) in str(props["summary_link"]) and "saved_at" in props
    body = str(props["body"])
    blocks = [
        "Первый.",
        "## Раздел",
        "- Завтра позвонить",
        "> Цитата",
        "| Тема | Дата |",
        "| А | Б |",
        'print("привет")',
        "[Источник](http://example.test/reference)",
        "`код`",
    ]
    assert [body.index(b) for b in blocks] == sorted(body.index(b) for b in blocks)
    assert all(
        t not in body
        for t in ("Реклама", "Меню", "![[Включение", "![фото]", "<img", "bad()")
    )
    assert "Нет задач" in app.message("/tasks", 3).text


HTTP = "http://example.test/article"
OK = response("<article><h1>Тема</h1><p>Текст</p></article>")


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (response(status=403), "доступ"),
        (response(status=500), "отказал"),
        (response("<article><h1>Только заголовок</h1></article>"), "текст"),
        (response("<form><input type=password></form>"), "вход"),
        (response("<h1>Вход</h1><p>Войдите в аккаунт, чтобы продолжить</p>"), "вход"),
        (OK.replace(b"text/html", b"application/pdf"), "формата"),
        (
            response(status=302, headers="Location: http://169.254.169.254/\r\n"),
            "запрещено",
        ),
        (response(status=302, headers="Location: file:///home/test/\r\n"), "запрещено"),
    ],
    ids=[
        "denied",
        "failure",
        "empty",
        "password",
        "login",
        "binary",
        "metadata",
        "scheme",
    ],
)
def test_failed_page_leaves_bookmark_without_retry(
    tmp_path: Path, reply: bytes, reason: str
) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)
    assert len(download(app, lambda req: reply)) == 1
    assert "Сохранена только ссылка" in app.messages[-1].text
    assert reason in app.messages[-1].text and reason in str(app.read()["reason"])
    assert app.read()["url"] == HTTP and app.read()["type"] == "bookmark"
    app.restart()
    assert not work(app)


@pytest.mark.parametrize(
    ("url", "ip"),
    [
        (HTTP, "127.0.0.1"),
        (HTTP, "172.21.1.1"),
        (HTTP, "168.63.129.16"),
        ("http://[::1]/", "1.1.1.1"),
        ("http://user:pass@example.test", "1.1.1.1"),
        ("http://localhost/", "1.1.1.1"),
    ],
    ids=["loopback", "lan", "service", "ipv6", "credentials", "localhost"],
)
def test_forbidden_destination_never_connects(
    tmp_path: Path, url: str, ip: str
) -> None:
    app = Scenario(tmp_path)
    app.message(url)
    assert not download(app, lambda req: OK, ip)
    assert "запрещено" in app.messages[-1].text


@pytest.mark.parametrize(
    ("hops", "extra", "kind"),
    [(5, 0, "article"), (6, 0, "bookmark"), (0, 1, "bookmark")],
)
def test_redirect_and_inflated_limits(
    tmp_path: Path, hops: int, extra: int, kind: str
) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)
    count = 0
    body = gzip.compress(b"<article><p>OK</p></article>".ljust(5 * 1024**2 + extra))

    def reply(request: str) -> bytes:
        nonlocal count
        count += 1
        if count <= hops:
            return response(status=302, headers=f"Location: /next{count}\r\n")
        return response(body, headers="Content-Encoding: gzip\r\n")

    assert len(download(app, reply)) == min(6, hops + 1)
    assert app.read()["type"] == kind


def test_moved_document_survives_interrupted_publication(tmp_path: Path) -> None:
    import os

    app = Scenario(tmp_path)
    app.message(HTTP)
    link = os.link

    def interrupt(src: str, dst: str, *, dst_dir_fd: int) -> None:
        link(src, dst, dst_dir_fd=dst_dir_fd)
        raise asyncio.CancelledError

    with patch("os.link", interrupt), pytest.raises(asyncio.CancelledError):
        download(app, lambda req: OK)
    (article,) = tmp_path.rglob("*.md")
    moved = article.rename(tmp_path / "Мой файл.md")
    moved.write_text(moved.read_text() + "\nПравка")
    app.restart()
    assert not download(app, lambda req: OK)
    assert "Не удалось завершить сохранение" in app.messages[-1].text
    assert list(tmp_path.rglob("*.md")) == [moved] and "Правка" in moved.read_text()


def test_slow_page_does_not_delay_tasks_or_reminder(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task 2026-10-06 в 01:30 звонок", 1)
    app.message(HTTP)

    async def run() -> None:
        gate = asyncio.Event()
        async with asyncio.timeout(5), site(lambda req: OK, gate=gate) as requests:
            task = asyncio.create_task(process(app))
            while not requests:
                await asyncio.sleep(0.01)
            await app.dispatcher.feed_update(
                app.bot, incoming(text="/tasks", message_id=3, date=app.sent)
            )
            assert "звонок" in visible(app.messages[-1])
            alerts = await asyncio.to_thread(app.tick, "2026-10-05T22:30Z")
            assert len(alerts) == 1 and "звонок" in alerts[0].text
            assert not task.done()
            gate.set()
            assert await task

    asyncio.run(run())
    assert "Статья сохранена" in app.messages[-1].text


@pytest.mark.parametrize("interrupt", [False, True])
def test_slow_download_is_never_repeated(tmp_path: Path, interrupt: bool) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)

    async def run() -> None:
        gate = asyncio.Event()
        loop = asyncio.get_running_loop()
        real_time = loop.time
        elapsed = 0.0
        async with site(lambda req: OK, gate=gate) as requests:
            with patch.object(loop, "time", side_effect=lambda: real_time() + elapsed):
                task = asyncio.create_task(process(app))
                for _ in range(500):
                    if requests:
                        break
                    await asyncio.sleep(0.01)
                assert requests
                if interrupt:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    elapsed += 30.1
                    assert await task
                    assert "Время" in app.messages[-1].text

    asyncio.run(run())
    app.restart()
    with patch("aiohttp.ClientSession.get", side_effect=AssertionError):
        assert work(app) == interrupt
    assert app.read()["type"] == "bookmark"


def test_privacy_checked_before_each_request(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)

    def close_folder(request: str) -> bytes:
        folder = tmp_path / "02 Материалы"
        folder.mkdir()
        (folder / ".private").touch()
        return response(status=302, headers="Location: /next\r\n")

    assert len(download(app, close_folder)) == 1
    assert app.read()["private"] is True and app.read()["type"] == "bookmark"


def test_private_reply_and_foreign_updates_do_not_leak(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    app.feed(incoming(text=HTTP, chat={"id": OWNER, "type": "group"}))
    app.feed(
        incoming(
            text=HTTP,
            **{"from": {"id": OWNER + 1, "is_bot": False, "first_name": "test"}},
        )
    )
    assert len(app.messages) == 1
    app.message("/note Закрыто", 3)
    app.feed(
        incoming(
            text=HTTP, message_id=4, reply_to_message=incoming(message_id=3).message
        )
    )
    app.feed(
        incoming(
            text=HTTP, message_id=5, reply_to_message=incoming(message_id=999).message
        )
    )
    with patch("aiohttp.ClientSession.get", side_effect=AssertionError):
        assert work(app) and work(app)
        assert not work(app)
    assert all("🔒" in answer.text for answer in app.messages[-2:])


def test_portable_names_preserve_existing_files(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    folder = tmp_path / "02 Материалы/Статьи"
    folder.mkdir(parents=True)
    (folder / "Тема.md").write_text("Первый")
    for number, title in enumerate(["Тема", "ТЕМА", "Тема:*?", "con"], 1):
        app.message(f"{HTTP}?number={number}", number)

        def reply(request: str, title: str = title, number: int = number) -> bytes:
            return response(f"<article><h1>{title}</h1><p>Текст {number}</p></article>")

        download(app, reply)
        assert "Статья сохранена" in app.messages[-1].text
    names = {f.name.casefold() for f in folder.iterdir()}
    assert (
        len(names) == 5
        and "con.md" not in names
        and (folder / "Тема.md").read_text() == "Первый"
    )
    assert not any(set(":*?") & set(name) for name in names)


def test_linked_folder_blocks_publication(tmp_path: Path) -> None:
    vault = tmp_path / "Vault"
    vault.mkdir()
    app = Scenario(vault)
    app.message(HTTP)
    (vault / "02 Материалы").symlink_to(tmp_path)
    assert not download(app, lambda req: OK)
    assert "Не удалось завершить сохранение" in app.messages[-1].text
    assert not list(tmp_path.rglob("*.md"))
