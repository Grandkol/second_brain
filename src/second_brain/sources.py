"""Recognize a source locally and read only its public HTML representation."""

import json
import re
from urllib.parse import parse_qs, urlsplit

from lxml import html

from second_brain.article_content import Article, clean, extract, parse_page, plain
from second_brain.article_http import Resource, Unavailable, check_url

FORMATS = {
    "article": ("Обычная статья", "статью"),
    "paper": ("Научная работа", "сведения о работе"),
    "youtube": ("Ролик YouTube", "описание ролика"),
    "github": ("Репозиторий GitHub", "репозиторий"),
    "telegram": ("Пост Telegram", "пост"),
}

METADATA_ONLY = {
    "paper": "Только метаданные или аннотация",
    "youtube": "Только описание и метаданные",
}

ARXIV = re.compile(
    r"/(?:abs|pdf|html)/((?:[0-9]{4}\.[0-9]{4,5}|[a-zA-Z.-]+/[0-9]{7})(?:v[0-9]+)?)(?:\.pdf)?/?"
)
DOI = re.compile(r"/(10\.[0-9]{4,9}/.+)")
POST = re.compile(r"/(?:s/)?([a-zA-Z][a-zA-Z0-9_]{3,31}/[1-9][0-9]*)/?")


def video_id(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".")
    value = ""
    if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}:
        if parts.path == "/watch":
            value = parse_qs(parts.query).get("v", [""])[0]
        elif parts.path.startswith(("/shorts/", "/live/", "/embed/")):
            value = parts.path.split("/")[2]
    elif host == "youtu.be":
        value = parts.path.strip("/")
    return value if re.fullmatch(r"[a-zA-Z0-9_-]{11}", value) else ""


def arxiv_id(url: str) -> str:
    parts = urlsplit(url)
    if parts.hostname in {"arxiv.org", "www.arxiv.org", "export.arxiv.org"} and (
        match := ARXIV.fullmatch(parts.path)
    ):
        return match[1]
    return ""


def identify(url: str) -> str:
    try:
        check_url(url)
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
        if (
            arxiv_id(url)
            or DOI.search(parts.path)
            or (host == "pubmed.ncbi.nlm.nih.gov" and parts.path.strip("/").isdigit())
            or (
                host in {"www.nature.com", "nature.com", "link.springer.com"}
                and parts.path.startswith(("/article/", "/articles/"))
            )
        ):
            return "paper"
        if video_id(url):
            return "youtube"
        if (
            host in {"github.com", "www.github.com"}
            and re.fullmatch(r"/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+/?", parts.path)
            and parts.path.split("/")[1].lower()
            not in {
                "topics",
                "orgs",
                "settings",
                "features",
                "marketplace",
                "users",
                "collections",
                "sponsors",
                "about",
                "enterprise",
                "login",
                "search",
            }
        ):
            return "github"
        if host in {"t.me", "telegram.me"} and POST.fullmatch(parts.path):
            return "telegram"
    except (Unavailable, ValueError):
        pass
    return "article"


def request_url(url: str, kind: str) -> str:
    if kind == "paper" and (identifier := arxiv_id(url)):
        return (
            urlsplit(url)
            ._replace(path="/abs/" + identifier, query="", fragment="")
            .geturl()
        )
    if kind == "telegram":
        parts = urlsplit(url)
        path = parts.path.removeprefix("/s/")
        return parts._replace(path=path, query="embed=1", fragment="").geturl()
    return url


def post(page: html.HtmlElement, url: str) -> Article:
    match = POST.fullmatch(urlsplit(url).path)
    if not match:
        raise Unavailable("Не удалось определить публикацию.")
    key = match[1]
    message = next(
        (
            node
            for node in page.iter()
            if node.get("data-post", "").lower() == key.lower()
        ),
        None,
    )
    if message is None:
        raise Unavailable("Публичный пост недоступен.")
    root = html.Element("article")
    channel = key.split("/")[0]
    published = ""
    for node in list(message.iterdescendants()):
        if "tgme_widget_message_text" in node.classes:
            node.tail = None
            root.append(node)
        elif "tgme_widget_message_owner_name" in node.classes:
            channel = plain(node.text_content()) or channel
        elif node.tag == "time":
            published = node.get("datetime", "")
        elif "tgme_widget_message_photo_wrap" in node.classes:
            image = re.search(
                r"""background-image:\s*url\(['"]?([^'")]+)""", node.get("style", "")
            )
            if image:
                root.append(html.Element("img", src=image[1]))
    if not plain(root.text_content()) and root.find("img") is None:
        raise Unavailable("Текст поста недоступен.")
    return Article(
        {
            "title": f"{channel} · {key.split('/')[1]}",
            "author": channel,
            "published": published or "Дата неизвестна",
        },
        root,
    )


def metadata(page: html.HtmlElement) -> dict[str, str]:
    values = {}
    for node in page.iter("meta", "link"):
        key = node.get("property") or node.get("name") or node.get("itemprop")
        value = node.get("content") or node.get("href")
        if key and value:
            values[key.lower()] = plain(value)
    return values


def paragraph(root: html.HtmlElement, value: str) -> None:
    node = html.Element("p")
    node.text = value
    root.append(node)


def repository(page: html.HtmlElement, url: str) -> Article:
    name = urlsplit(url).path.strip("/")
    meta = metadata(page)
    description = meta.get("og:description") or meta.get("description")
    revision = meta.get("current-oid") or meta.get(
        "octolytics-dimension-repository_network_root_nwo_sha"
    )
    if not revision:
        for script in page.iter("script"):
            match = re.search(
                r'"currentOid"\s*:\s*"([a-f0-9]{7,64})"', script.text or ""
            )
            if match:
                revision = match[1]
                break
    topics = []
    for node in page.iter("a"):
        href = node.get("href", "")
        if (
            "topic-tag" in node.classes
            or href.startswith("/topics/")
            or "/search?l=" in href
        ):
            topics.append(plain(node.text_content()))
    clean(page)
    readme = next(
        (
            node
            for node in page.iter("article")
            if "markdown-body" in node.classes
            or any(
                parent.get("id", "").lower() == "readme"
                for parent in node.iterancestors()
            )
        ),
        None,
    )
    if readme is None and not (
        description
        or topics
        or revision
        or meta.get("octolytics-dimension-repository_nwo")
    ):
        raise Unavailable("Не удалось получить сведения о репозитории.")
    root = html.Element("article")
    paragraph(root, description or "Описание недоступно.")
    paragraph(
        root,
        "Языки и технологии — " + (", ".join(dict.fromkeys(topics)) or "нет сведений"),
    )
    fields = {
        "title": name,
        "revision": revision or "Не указана",
        "completeness": "Карточка и README",
    }
    if readme is not None and plain(readme.text_content()):
        readme.tail = None
        root.append(readme)
    else:
        fields.update(completeness="Только карточка", reason="README недоступен.")
        paragraph(root, fields["reason"])
    body = readme.text_content() if readme is not None else ""
    return Article(fields, root, source_text=(description or "") + "\n" + body)


def video(page: html.HtmlElement, url: str) -> Article:
    meta = metadata(page)
    key = video_id(url)
    if meta.get("videoid", key) != key:
        raise Unavailable("Не удалось подтвердить адрес ролика.")
    title = meta.get("og:title") or meta.get("title")
    channel = meta.get("author") or meta.get("name")
    description = meta.get("og:description") or meta.get("description")
    duration = meta.get("duration") or meta.get("video:duration")
    published = meta.get("uploaddate") or meta.get("datepublished")
    for node in page.iter("script"):
        data = node.text or ""
        marker = re.search(r'"videoDetails"\s*:\s*', data)
        if not marker:
            continue
        try:
            details, _ = json.JSONDecoder().raw_decode(data, marker.end())
        except (ValueError, RecursionError):
            continue
        if isinstance(details, dict) and details.get("videoId") == key:
            for field in ("shortDescription", "author", "title", "lengthSeconds"):
                value = details.get(field)
                if not isinstance(value, str) or re.search(
                    r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", value
                ):
                    details[field] = ""
            description = details["shortDescription"] or description
            channel = details["author"] or channel
            title = details["title"] or title
            duration = duration or details["lengthSeconds"]
            break
    if not (title or description or channel):
        raise Unavailable("Сведения о ролике недоступны.")
    root = html.Element("article")
    scope = "Только описание и метаданные"
    paragraph(root, scope)
    fields = {
        "title": title or "Название недоступно",
        "author": channel or "Канал неизвестен",
        "published": published or "Дата неизвестна",
        "duration": duration or "Длительность неизвестна",
        "video_id": key,
        "completeness": scope,
    }
    if not description:
        fields["reason"] = "Описание недоступно."
    for line in (description or fields["reason"]).splitlines():
        paragraph(root, line)
    return Article(fields, root, source_text=description or "")


def paper(page: html.HtmlElement, url: str) -> Article:
    meta = metadata(page)
    authors = [
        plain(node.get("content", ""))
        for node in page.iter("meta")
        if node.get("name", "").lower() in {"citation_author", "dc.creator"}
    ]
    doi = DOI.search(urlsplit(url).path)
    identifier = (
        meta.get("citation_doi")
        or meta.get("citation_arxiv_id")
        or meta.get("citation_pmid")
        or arxiv_id(url)
        or (doi[1] if doi else "")
    )
    title = meta.get("citation_title") or meta.get("dc.title") or meta.get("og:title")
    venue = (
        meta.get("citation_journal_title")
        or meta.get("citation_conference_title")
        or meta.get("citation_publisher")
        or ("arXiv" if arxiv_id(url) else meta.get("og:site_name"))
    )
    date = (
        meta.get("citation_publication_date")
        or meta.get("citation_date")
        or meta.get("dc.date")
        or ""
    )
    year = re.search(r"[0-9]{4}", date)
    revision = re.search(r"v[0-9]+$", arxiv_id(url))
    clean(page)
    abstract = meta.get("citation_abstract") or meta.get("dc.description") or ""
    for node in page.iter():
        if node.get("id", "").lower() == "abstract" or "abstract" in node.classes:
            abstract = plain(node.text_content()) or abstract
            break
    if not (title or authors or abstract or venue and year):
        raise Unavailable("Сведения о работе недоступны.")
    root = html.Element("article")
    scope = "Аннотация" if abstract else "Только метаданные"
    paragraph(root, scope)
    fields = {
        "title": title or "Название недоступно",
        "author": ", ".join(authors) or meta.get("author") or "Авторы неизвестны",
        "identifier": identifier or "Не указан",
        "site": venue or "Издание неизвестно",
        "year": year[0] if year else "Год неизвестен",
        "revision": meta.get("citation_version")
        or (revision[0] if revision else "Не указана"),
        "completeness": scope,
    }
    if not abstract:
        fields["reason"] = "Аннотация недоступна."
    paragraph(root, abstract or fields["reason"])
    if pdf := meta.get("citation_pdf_url"):
        anchor = html.Element("a", href=pdf)
        anchor.text = "PDF"
        root.append(anchor)
    return Article(fields, root, source_text=abstract)


def extract_source(resource: Resource, kind: str, url: str) -> Article:
    if kind == "article":
        return extract(resource)
    page = parse_page(resource)
    if kind == "paper":
        article = paper(page, url)
    elif kind == "youtube":
        article = video(page, url)
    elif kind == "github":
        article = repository(page, url)
    else:
        clean(page)
        article = post(page, url)
    article.fields["final_url"] = resource.url
    return article
