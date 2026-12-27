import re
import shutil
from base64 import b64decode
from pathlib import Path
from urllib.parse import unquote

import pytest

from tests.integration.article_site import download, response
from tests.integration.scenario import Scenario

pytestmark = pytest.mark.usefixtures("database", "legacy_web_images")

HTTP = "http://example.test/article"
PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
IMAGES = Path("08 Вложения/Изображения")


def picture(data: bytes, kind: str = "png") -> bytes:
    return response(data).replace(b"text/html", f"image/{kind}".encode(), 1)


def test_article_with_local_images_after_sync(tmp_path: Path) -> None:
    vault = tmp_path / "source"
    vault.mkdir()
    app = Scenario(vault)
    app.message(HTTP)

    def serve(request: str) -> bytes:
        if "/article " in request:
            return response(status=302, headers="Location: /dir/final\r\n")
        if "/dir/final " in request:
            return response("""<article>Описание<figure><img src="first.png" alt="Первый">
            <figcaption>Подпись</figcaption></figure><img src="../aux.jpg?x=*">
            <img src="./first.png" alt="Снова"></article>""")
        if "/dir/first.png " in request:
            return picture(PNG)
        if "/aux.jpg?x=* " in request:
            return picture(sample("PNG"))
        return response(status=404)

    requests = download(app, serve)
    target = tmp_path / "copy"
    shutil.copytree(vault, target)
    for root in vault, target:
        (file,) = root.rglob("*.md")
        body = file.read_text()
        links = re.findall(r"!\[(.*?)\]\((.*?)\)", body)
        assert [alt for alt, _ in links] == ["Первый", "", "Снова"]
        assert "Подпись" in body
        paths = [(file.parent / unquote(path)).resolve() for _, path in links]
        assert [path.read_bytes() for path in paths] == [PNG, sample("PNG"), PNG]
        assert len(set(paths)) == 2 and set(paths) == set(
            (root / IMAGES).rglob("*.png")
        )
        assert all("aux" not in path.name for path in paths)
    assert len(requests) == 4


def sample(kind: str) -> bytes:
    from io import BytesIO

    from PIL import Image

    data = BytesIO()
    Image.new("RGB", (4, 3), "orange").save(data, kind)
    return data.getvalue()


def test_only_verified_images_are_embedded(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)
    resources = {
        "/jpg": picture(sample("JPEG"), "jpeg"),
        "/webp": picture(sample("WEBP"), "webp"),
        "/broken": picture(PNG[:40]),
        "/wrong": picture(PNG, "jpeg"),
        "/other": picture(sample("GIF"), "gif"),
        "/offline": response(status=503),
        "/blocked": response(status=302, headers="Location: http://127.0.0.1/\r\n"),
        "/valid": picture(PNG),
    }
    page = response(
        '<article>Описание<img src="file:///tmp/bad">'
        + "".join(f'<img src="{path}" alt="Опыт">' for path in resources)
        + "</article>"
    )
    assert len(download(app, lambda r: resources.get(r.split()[1], page))) == 9
    body = str(app.read()["body"])
    assert "Описание" in body and body.count("Иллюстрация пропущена") == 6
    assert "изображен" in app.messages[-1].text and "reason" in app.read()
    assert "http:" not in body and "file:" not in body
    assert {p.suffix for p in (tmp_path / IMAGES).rglob("*") if p.is_file()} == {
        ".jpg",
        ".webp",
        ".png",
    }


MIB = 1024**2


@pytest.mark.parametrize(
    ("sizes", "saved", "requested"),
    [
        ([len(PNG)] * 20, 20, 20),
        ([8 * MIB] * 4, 4, 4),
        ([len(PNG)] * 21, 20, 20),
        ([8 * MIB] * 4 + [len(PNG)], 4, 4),
        ([8 * MIB] * 3 + [8 * MIB - len(PNG) + 1, len(PNG)], 4, 5),
        ([8 * MIB + 1, len(PNG)], 1, 2),
    ],
    ids=["count-exact", "sum-exact", "count", "sum", "sum-overflow", "individual"],
)
def test_image_limits(
    tmp_path: Path, sizes: list[int], saved: int, requested: int
) -> None:
    import gzip

    app = Scenario(tmp_path)
    app.message(HTTP)

    def serve(request: str) -> bytes:
        path = request.split()[1]
        if path == "/article":
            return response(
                "<article>Описание"
                + "".join(f'<img src="/{i}">' for i in range(len(sizes)))
                + "</article>"
            )
        data = gzip.compress(PNG.ljust(sizes[int(path[1:])]), compresslevel=1)
        return picture(data).replace(
            b"Connection:", b"Content-Encoding: gzip\r\nConnection:", 1
        )

    assert len(download(app, serve)) == 1 + requested
    images = list(tmp_path.rglob("*.png"))
    assert len(images) == saved
    missing = len(sizes) - saved
    assert str(app.read()["body"]).count("Иллюстрация пропущена") == missing
    assert ("пропущены" in app.messages[-1].text) == bool(missing)
    if not missing:
        assert sorted(p.stat().st_size for p in images) == sorted(sizes)


def test_shared_deadline_keeps_finished_images(tmp_path: Path) -> None:
    import asyncio
    from unittest.mock import patch

    from tests.integration.article_site import process, site

    app = Scenario(tmp_path)
    app.message(HTTP)
    elapsed = 0.0

    def serve(request: str) -> bytes:
        nonlocal elapsed
        if "/article " in request:
            elapsed = 24
            return response(
                '<article>Описание<img src="/one"><img src="/two"></article>'
            )
        elapsed = 29.999 if "/one " in request else 30.001
        return picture(PNG)

    async def run() -> None:
        loop = asyncio.get_running_loop()
        async with site(serve) as requests:
            with patch.object(loop, "time", side_effect=lambda: 100.0 + elapsed):
                assert await process(app)
            assert len(requests) == 3

    asyncio.run(run())
    assert app.read()["type"] == "article"
    assert str(app.read()["body"]).count("Иллюстрация пропущена") == 1
    assert len(list(tmp_path.rglob("*.png"))) == 1
    assert "изображен" in app.messages[-1].text


def test_retry_keeps_filename_uuid_and_publishes_once(tmp_path: Path) -> None:
    import asyncio

    from tests.integration.article_site import process

    app = Scenario(tmp_path)
    app.message(HTTP)
    download(app, lambda r: response(status=503))
    prompt = app.messages[-1]
    (file,) = tmp_path.rglob("*.md")
    bookmark = app.read()
    assert file.name in prompt.text and "дополнит" in prompt.text
    app.click(prompt, "Попробовать снова")
    app.click(prompt, "Попробовать снова", query="twice")
    requests = download(
        app, lambda r: response("<article><h1>Статья</h1>Восстановлено</article>")
    )
    assert len(requests) == 1
    assert file.is_file() and app.read()["id"] == bookmark["id"]
    assert app.read()["type"] == "article" and "Восстановлено" in file.read_text()
    app.restart()
    app.click(prompt, "Попробовать снова", query="later")
    assert not asyncio.run(process(app))


def illustrated(request: str) -> bytes:
    if "/article " in request:
        return response('<article><h1>Тема</h1>Описание<img src="/aux"></article>')
    return picture(PNG)


@pytest.mark.parametrize(
    ("label", "count"),
    [
        ("Оставить ссылку", 0),
        ("Только текст", 1),
        ("Текст и изображения", 2),
    ],
    ids=["keep", "text", "images"],
)
def test_private_download_requires_owner_choice(
    tmp_path: Path, label: str, count: int
) -> None:
    import asyncio

    from tests.integration.article_site import process
    from tests.test_capture import OWNER

    app = Scenario(tmp_path)
    app.message("/private_on", 1)
    app.message(HTTP)
    assert not download(app, illustrated)
    prompt = app.messages[-1]
    bookmark = app.read()
    assert bookmark["private"] is True and bookmark["type"] == "bookmark"
    app.click(prompt, label, sender=OWNER + 1)
    app.click(prompt, label, group=True)
    assert app.messages[-1] is prompt and not asyncio.run(process(app))
    app.click(prompt, label)
    if count:
        assert len(download(app, illustrated)) == count
        assert app.read()["type"] == "article"
    app.click(prompt, "Текст и изображения", query="duplicate")
    assert not asyncio.run(process(app))
    assert app.read()["private"] is True and bookmark["id"] == app.read()["id"]
    assert all("Тема" not in p.name for p in tmp_path.rglob("*"))
    if count == 2:
        (image,) = tmp_path.rglob("*.png")
        assert (image.parent / ".private").is_file()
    else:
        assert not list(tmp_path.rglob("*.png"))


@pytest.mark.parametrize(
    "change", ["restart", "folder", "duplicate", "unknown", "page", "mode"]
)
def test_private_grant_rechecked(tmp_path: Path, change: str) -> None:
    from tests.test_capture import incoming

    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    if change == "unknown":
        app.feed(
            incoming(
                text=HTTP,
                message_id=2,
                reply_to_message=incoming(message_id=98).message,
            )
        )
    else:
        app.message(HTTP)
    assert not download(app, illustrated)
    prompt = app.messages[-1]
    app.click(prompt, "Текст и изображения")
    if change == "restart":
        app.restart()
    if change == "mode":
        app.message("/private_on", 3)
    if change == "duplicate":
        (backup,) = tmp_path.rglob("*.md")
        shutil.copyfile(backup, tmp_path / "duplicate.md")

    def close() -> None:
        folder = tmp_path / IMAGES
        folder.mkdir(parents=True)
        (folder / ".private").touch()

    if change == "folder":
        close()

    def reply(request: str) -> bytes:
        if change == "page" and "/article " in request:
            close()
        return illustrated(request)

    assert len(download(app, reply)) == (1 if change == "page" else 0)
    assert not list(tmp_path.rglob("*.png"))
    if change not in ("page", "duplicate", "unknown"):
        assert app.read()["type"] == "bookmark"
        app.click(app.messages[-1], "Только текст")
        assert len(download(app, illustrated)) == 1
        assert app.read()["type"] == "article"


@pytest.mark.parametrize("when", ["before", "during"])
def test_changed_bookmark_requires_new_choice(tmp_path: Path, when: str) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)
    download(app, lambda r: response(status=503))
    prompt = app.messages[-1]
    (file,) = tmp_path.rglob("*.md")
    revised = (
        file.read_text().replace("type: bookmark", "type: bookmark\ntags: [проект]")
        + "\n\n## Мой комментарий\n\nРучная правка"
    )
    if when == "before":
        file.write_text(revised)
    app.click(prompt, "Попробовать снова")

    def edit(request: str) -> bytes:
        file.write_text(revised)
        return illustrated(request)

    assert len(download(app, edit)) == (1 if when == "during" else 0)
    assert file.read_text() == revised and not list(tmp_path.rglob("*.png"))
    assert "измен" in app.messages[-1].text
    app.click(app.messages[-1], "Попробовать снова")
    assert len(download(app, illustrated)) == 2
    assert "Ручная правка" in file.read_text() and app.read()["type"] == "article"
    assert app.read()["tags"] == ["проект"] and "reason" not in app.read()


def test_retry_rechecks_before_replacing_bookmark(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    app.message(HTTP)
    assert not download(app, illustrated)
    prompt = app.messages[-1]
    (file,) = tmp_path.rglob("*.md")
    bookmark = file.read_bytes()
    app.click(prompt, "Только текст")

    def close(request: str) -> bytes:
        (file.parent / ".private").touch()
        return illustrated(request)

    assert len(download(app, close)) == 1
    assert file.read_bytes() == bookmark
    assert "доступ" in app.messages[-1].text
    app.click(app.messages[-1], "Текст и изображения")
    assert len(download(app, illustrated)) == 2
    assert app.read()["type"] == "article"


@pytest.mark.parametrize("interrupt", ["public", "private", "changed"])
def test_resume_after_image_publication(tmp_path: Path, interrupt: str) -> None:
    import asyncio
    import os
    from unittest.mock import patch

    app = Scenario(tmp_path)
    if interrupt == "private":
        app.message("/save_private", 1)
    app.message(HTTP)
    if interrupt == "private":
        assert not download(app, illustrated)
        app.click(app.messages[-1], "Текст и изображения")
    link = os.link

    def stop(src: str, dst: str, *, dst_dir_fd: int) -> None:
        link(src, dst, dst_dir_fd=dst_dir_fd)
        if dst.endswith(".png"):
            raise asyncio.CancelledError

    with patch("os.link", stop), pytest.raises(asyncio.CancelledError):
        download(app, illustrated)
    (image,) = tmp_path.rglob("*.png")
    assert image.read_bytes() == PNG
    if interrupt == "changed":
        image.write_bytes(b"edited")
    app.restart()
    assert not download(app, illustrated)
    if interrupt == "changed":
        assert "Не удалось" in app.messages[-1].text
        assert image.read_bytes() == b"edited" and not list(tmp_path.rglob("*.md"))
    else:
        assert "Статья сохранена" in app.messages[-1].text
        assert app.read()["type"] == "article"
        assert list(tmp_path.rglob("*.png")) == [image] and image.read_bytes() == PNG


def test_private_failure_needs_fresh_choice_and_blocks_local_targets(
    tmp_path: Path,
) -> None:
    import asyncio

    from tests.integration.article_site import process

    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    app.message(HTTP)
    assert not download(app, illustrated)
    prompt = app.messages[-1]
    app.click(prompt, "Текст и изображения")
    assert len(download(app, lambda r: response(status=503))) == 1
    retry = app.messages[-1]
    assert "🔒" in retry.text and "отказал" in retry.text
    app.restart()
    app.click(prompt, "Текст и изображения")
    assert not asyncio.run(process(app))
    app.click(retry, "Только текст")
    assert (
        len(
            download(
                app,
                lambda r: response(
                    status=302, headers="Location: http://127.0.0.1/\r\n"
                ),
            )
        )
        == 1
    )
    assert "запрещено" in app.messages[-1].text
    assert app.messages[-1].reply_markup is None


def test_access_closed_during_attachment_publication(tmp_path: Path) -> None:
    import os
    from unittest.mock import patch

    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    app.message(HTTP)
    assert not download(app, illustrated)
    app.click(app.messages[-1], "Текст и изображения")
    (file,) = tmp_path.rglob("*.md")
    bookmark = file.read_bytes()
    link = os.link

    def close(src: str, dst: str, *, dst_dir_fd: int) -> None:
        link(src, dst, dst_dir_fd=dst_dir_fd)
        if dst.endswith(".png"):
            (file.parent / ".private").touch()

    with patch("os.link", close):
        download(app, illustrated)
    assert file.read_bytes() == bookmark
    assert "доступ" in app.messages[-1].text
