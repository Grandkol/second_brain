import asyncio
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.integration.article_site import download, process, response
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_article_images import PNG, picture
from tests.test_capture import OWNER

pytestmark = pytest.mark.usefixtures("database")

POST = "http://t.me/fieldnotes/42"
PAGE = """<div data-post="fieldnotes/41"><div class="tgme_widget_message_text">Сосед</div><img src="/skip"></div>
<div data-post="fieldnotes/42"><a class="tgme_widget_message_owner_name">Полевой журнал</a>
<div class="tgme_widget_message_text js-message_text">Берёзы<br>![[Подмена]] <a href="/outside">Ссылка</a></div>
<a class="tgme_widget_message_photo_wrap" style="background-image:url('/image')"></a>
<time datetime="2026-10-04"></time><img src="/avatar"></div>"""


def test_post_plan_and_offline_copies(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    app = Scenario(vault)
    with patch("aiohttp.ClientSession.get", side_effect=AssertionError):
        plan = app.message(POST)
        assert "Пост Telegram" in visible(plan) and "Изменить способ" in visible(plan)
        app.click(plan, "Сохранить пост", sender=OWNER + 1)
        app.click(plan, "Сохранить пост", group=True)
        assert not asyncio.run(process(app))
        assert not list(vault.rglob("*.md"))
        app.restart()
        app.click(plan, "Сохранить пост")
    requests = download(
        app, lambda r: picture(PNG) if "/image " in r else response(PAGE)
    )
    assert (
        len(requests) == 2
        and "/fieldnotes/42?" in requests[0]
        and "/image " in requests[1]
    )
    result = app.read()
    assert result["source_kind"] == "telegram" and result["url"] == POST
    assert result["published"] == "2026-10-04" and result["author"] == "Полевой журнал"
    assert str(result["final_url"]).startswith(POST) and result["saved_at"]
    copy = shutil.copytree(vault, tmp_path / "copy")
    for root in vault, copy:
        (file,) = root.rglob("*.md")
        (image,) = root.rglob("*.png")
        assert image.read_bytes() == PNG and image.name in file.read_text()
        assert "Берёзы" in file.read_text() and "Сосед" not in file.read_text()
        assert "![[Подмена" not in file.read_text()


REPO = "http://github.com/garden/camera"


@pytest.mark.parametrize("with_readme", [True, False])
def test_repository_card(tmp_path: Path, with_readme: bool) -> None:
    app = Scenario(tmp_path)
    app.click(app.message(REPO), "Сохранить репозиторий")
    page = """<head><meta property="og:description" content="Camera utilities">
    <meta name="current-oid" content="123abc"></head>
    <aside><a href="/garden/camera/search?l=python"><span>Python</span> 90%</a>
    <a class="topic-tag" href="/topics/astronomy">astronomy</a></aside>
    <article>Other content</article>"""
    if with_readme:
        page += """<div id="readme"><article class="markdown-body"><h2>Guide</h2>
        <pre>echo test</pre><ul><li>Install</li></ul>
        <script>run()</script></article>Other content</div>"""
    assert len(download(app, lambda r: response(page))) == 1
    result = app.read()
    assert result["source_kind"] == "github" and result["title"] == "garden/camera"
    assert result["revision"] == "123abc"
    body = str(result["body"])
    assert "Camera utilities" in body and "Python" in body and "astronomy" in body
    assert "Other content" not in body and "run()" not in body
    if with_readme:
        assert "## Guide" in body and "```\necho test" in body and "- Install" in body
    else:
        assert "README недоступен" in body and "README недоступен" in visible(
            app.messages[-1]
        )


@pytest.mark.parametrize("with_description", [True, False])
def test_video_metadata_only(tmp_path: Path, with_description: bool) -> None:
    app = Scenario(tmp_path)
    url = "http://www.youtube.com/watch?v=Qr4mnop3456&list=2"
    app.click(app.message(url), "Сохранить описание ролика")
    page = """<meta property="og:title" content="Night sky">
    <meta itemprop="uploadDate" content="2026-01-02">
    <link itemprop="name" content="Garden videos">
    <meta itemprop="duration" content="PT2M"><video src="/video"></video>
    <track src="/captions"><img src="/image"><p>Ignore</p>"""
    if with_description:
        page += '<meta property="og:description" content="Guide to stars">'
    assert len(download(app, lambda r: response(page))) == 1
    result = app.read()
    assert result["source_kind"] == "youtube" and result["title"] == "Night sky"
    assert result["author"] == "Garden videos" and result["duration"] == "PT2M"
    assert result["published"] == "2026-01-02" and result["video_id"] == "Qr4mnop3456"
    body = str(result["body"])
    assert "Только описание и метаданные" in body and "Ignore" not in body
    assert ("Guide to stars" if with_description else "Описание недоступно") in body


@pytest.mark.parametrize(
    ("url", "identifier", "abstract"),
    [
        ("http://doi.org/10.1234/forest", "10.1234/forest", True),
        ("http://arxiv.org/pdf/2512.10001v2.pdf", "2512.10001v2", True),
        ("http://journal.test/doi/10.1234/forest", "10.1234/forest", False),
    ],
    ids=["doi", "arxiv", "publisher"],
)
def test_scientific_publication(
    tmp_path: Path, url: str, identifier: str, abstract: bool
) -> None:
    app = Scenario(tmp_path)
    app.click(app.message(url), "Сохранить сведения о работе")
    page = """<meta name="citation_title" content="Forest">
        <meta name="citation_author" content="M. Green">
        <meta name="citation_author" content="A. Wood">
        <meta name="citation_journal_title" content="Botany">
        <meta name="citation_date" content="2025/12/14">
        <meta name="citation_pdf_url" content="http://journal.test/document.pdf">
        <p>Unrelated text</p>"""
    if abstract:
        page += '<blockquote class="abstract mathjax">Evidence from trees.</blockquote>'

    def serve(r: str) -> bytes:
        if "Host: doi.org" in r:
            return response(
                status=302, headers="Location: http://journal.test/study\r\n"
            )
        return response(page)

    requests = download(app, serve)
    assert all(".pdf" not in request for request in requests)
    assert len(requests) == (2 if "doi.org" in url else 1)
    result = app.read()
    assert result["source_kind"] == "paper" and result["title"] == "Forest"
    assert result["author"] == "M. Green, A. Wood" and result["site"] == "Botany"
    assert result["year"] == "2025" and result["identifier"] == identifier
    if "arxiv" in url:
        assert result["revision"] == "v2" and "/abs/" in requests[0]
    body = str(result["body"])
    assert "Unrelated text" not in body and "document.pdf" in body
    if abstract:
        assert "Аннотация" in body and "Evidence from trees." in body
    else:
        assert "Только метаданные" in body and "Аннотация недоступна" in body


def test_unavailable_post_task_and_explicit_format_change(tmp_path: Path) -> None:
    from tests.integration.test_task_article_plans import read

    app = Scenario(tmp_path)
    plan = app.message(POST + "\nПрочитать завтра вечером")
    app.click(plan, "Сохранить пост и задачу")
    assert (
        len(
            download(
                app, lambda _: response('<div data-post="fieldnotes/41">Other</div>')
            )
        )
        == 1
    )
    receipt = app.messages[-1]
    assert "Публичный пост недоступен" in receipt.text
    for action in ("Попробовать снова", "Оставить ссылку", "Изменить способ"):
        assert action in visible(receipt)
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    (bookmark,) = (tmp_path / "02 Материалы").rglob("*.md")
    assert (
        read(bookmark)["type"] == "bookmark"
        and read(task)["source_id"] == read(bookmark)["id"]
    )
    app.restart()
    assert not asyncio.run(process(app))
    app.click(receipt, "Изменить способ")
    retry = app.messages[-1]
    assert "Обычная статья" in visible(retry)
    app.click(receipt, "Попробовать снова")
    assert not asyncio.run(process(app))
    app.click(retry, "Попробовать снова")
    requests = download(app, lambda _: response("<article>Readable</article>"))
    assert len(requests) == 1 and "embed" not in requests[0]
    assert read(bookmark)["source_kind"] == "article" and "Readable" in str(
        read(bookmark)["body"]
    )
    assert read(task)["source_id"] == read(bookmark)["id"]
    assert len(list(tmp_path.rglob("*.md"))) == 2


def test_private_paper_redirect_never_requests_pdf(tmp_path: Path) -> None:
    from aiogram.types import LinkPreviewOptions

    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError) as dns:
        plan = app.message("http://doi.org/10.1234/forest")
        assert "🔒" in plan.text and "Сохранить закладку" in visible(plan)
        assert "Текст и изображения" not in visible(plan)
        assert (
            isinstance(plan.link_preview_options, LinkPreviewOptions)
            and plan.link_preview_options.is_disabled
        )
        app.click(plan, "Только текст")
        assert "Только метаданные или аннотация" in visible(app.messages[-1])
        assert not asyncio.run(process(app))
        app.click(app.messages[-1], "Сохранить сведения о работе")
        dns.assert_not_called()
    requests = download(
        app,
        lambda _: response(
            status=302, headers="Location: http://journal.test/document.pdf\r\n"
        ),
    )
    assert len(requests) == 1
    assert "PDF" in visible(app.messages[-1])
    assert app.read()["type"] == "bookmark" and app.read()["private"] is True
    assert app.read()["final_url"] == "http://journal.test/document.pdf"


def test_closed_parent_suppresses_stale_plan_and_receipt(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    plan = app.message(POST)
    app.click(plan, "Сохранить пост")
    download(app, lambda r: picture(PNG) if "/image " in r else response(PAGE))
    assert "Полевой журнал" in app.messages[-1].text
    (tmp_path / "02 Материалы" / ".private").touch()
    repeated = app.message(POST)
    assert "🔒" in repeated.text and "Полевой журнал" not in repeated.text
    plan = app.message(REPO, 3)
    assert "🔒" in plan.text and "Сохранить закладку" in visible(plan)
    app.click(plan, "Только текст")
    app.click(app.messages[-1], "Сохранить репозиторий")
    assert (
        len(
            download(
                app,
                lambda r: response(
                    '<article class="markdown-body">Guide<img src="/skip"></article>'
                ),
            )
        )
        == 1
    )
    assert "🔒" in app.messages[-1].text


def test_malformed_player_data_keeps_safe_metadata(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.click(app.message("http://youtu.be/Qr4mnop3456"), "Сохранить описание ролика")
    page = r"""<meta property="og:title" content="Orion">
    <meta property="og:description" content="Constellation">
    <script>var data={"videoDetails":{"videoId":"Qr4mnop3456","shortDescription":"bad\u0000data"}}</script>"""
    assert len(download(app, lambda _: response(page))) == 1
    assert "Constellation" in str(app.read()["body"])
