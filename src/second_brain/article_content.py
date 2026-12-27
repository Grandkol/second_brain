"""Translate untrusted HTML to a small, inert Markdown vocabulary."""

import re
from dataclasses import dataclass, field
from hashlib import sha256
from html import escape as escape_html
from urllib.parse import quote, urljoin, urlsplit

from lxml import etree, html

from second_brain.article_http import Resource, Unavailable

NO_TEXT = "Не удалось выделить текст статьи."
NOISE = re.compile(
    r"(?:^|[\s_-])(ad|ads|advert|advertisement|banner|promo|social|menu|navigation|sidebar|comments|share|related|cookie|sponsored)(?:$|[\s_-])",
    re.IGNORECASE,
)


@dataclass
class Article:
    fields: dict[str, str]
    root: html.HtmlElement
    images: dict[str, tuple[str, bytes]] = field(default_factory=dict)

    source_text: str | None = None

    def fingerprints(self) -> dict[str, object]:
        text = (
            self.source_text
            if self.source_text is not None
            else self.root.text_content()
        )
        digests = {
            url: sha256(data).hexdigest() for url, (_, data) in self.images.items()
        }
        return {
            "source_digest": text_digest(text),
            "attachment_digests": [
                digests.get(image_url(node, self.fields["final_url"]), "")
                for node in self.root.iter("img")
                if not any(
                    parent.tag in {"pre", "code"} for parent in node.iterancestors()
                )
            ],
        }

    @property
    def body(self) -> str:
        return markdown(self.root, self).strip()


def text_digest(text: str) -> str:
    return sha256(text.strip().encode()).hexdigest() if text.strip() else ""


def image_url(node: html.HtmlElement, base: str) -> str:
    try:
        src = node.get("src", "").strip()
        if src and not src.startswith("#"):
            return urljoin(base, src).partition("#")[0]
    except ValueError:
        pass
    return ""


def plain(text: str) -> str:
    return " ".join(text.split())


def escape(text: str) -> str:
    text = re.sub(r"\s+", " ", text)
    return re.sub(r"([\\`*_{}\[\]#!|~$%])", r"\\\1", escape_html(text, quote=False))


def link(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme in ("http", "https")
            and parsed.hostname
            and "@" not in parsed.netloc
        ):
            return quote(url, safe=":/?#@&=+;%,-._~")
    except ValueError:
        pass
    return ""


def markdown(node: html.HtmlElement, article: Article) -> str:
    base = article.fields["final_url"]
    tag = node.tag
    if tag == "br":
        return "\n"
    if tag == "img":
        alt = escape(node.get("alt", ""))
        image = article.images.get(image_url(node, base))
        if image:
            return f"![{alt}]({quote(image[0])})"
        return " [Иллюстрация пропущена] " + alt
    if tag in ("pre", "code"):
        text = node.text_content()
        width = max((len(run) for run in re.findall(r"`+", text)), default=0) + 1
        if tag == "pre":
            fence = "`" * max(3, width)
            return f"\n\n{fence}\n{text.rstrip(chr(10))}\n{fence}\n\n"
        fence = "`" * width
        pad = " " if width > 1 else ""
        return f"{fence}{pad}{plain(text)}{pad}{fence}"
    if tag == "table":
        rows = []
        for row in node.iter("tr"):
            cells = [
                plain(markdown(cell, article))
                for cell in row
                if cell.tag in {"th", "td"}
            ]
            if cells:
                rows.append("| " + " | ".join(cells) + " |")
                if len(rows) == 1:
                    rows.append("| " + " | ".join("---" for _ in cells) + " |")
        return "\n\n" + "\n".join(rows) + "\n\n"
    result = escape(node.text or "") + "".join(
        markdown(child, article) + escape(child.tail or "") for child in node
    )
    text = result.strip()
    if tag == "a" and text:
        try:
            target = link(urljoin(base, node.get("href", "")))
        except ValueError:
            target = ""
        if target and node.get("href"):
            return f"[{text}]({target})"
    if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
        return "\n\n" + "#" * int(tag[1]) + " " + text + "\n\n"
    if tag == "li":
        parent = node.getparent()
        marker = "1." if parent is not None and parent.tag == "ol" else "-"
        return f"\n{marker} {text}"
    if tag == "blockquote":
        return "\n\n> " + text.replace("\n", "\n> ") + "\n\n"
    if tag in ("p", "div", "article", "section", "figure", "figcaption", "ul", "ol"):
        return "\n\n" + text + "\n\n"
    return result


def html_encoding(resource: Resource) -> str:
    if resource.charset:
        return resource.charset
    # Inspect the header before falling back to UTF-8. libxml defaults to Latin-1.
    prefix = resource.data[:4096]
    if b"charset" in prefix.lower():
        header = html.document_fromstring(
            prefix, parser=html.HTMLParser(no_network=True)
        )
        for node in header.iter("meta"):
            if encoding := node.get("charset"):
                return encoding.strip()
            if node.get("http-equiv", "").lower() == "content-type":
                match = re.search(
                    r"charset\s*=\s*([a-z0-9._-]+)",
                    node.get("content", ""),
                    re.IGNORECASE,
                )
                if match:
                    return match[1]
    return "utf-8"


def parse_page(resource: Resource) -> html.HtmlElement:
    if resource.mime not in ("text/html", "application/xhtml+xml"):
        raise Unavailable("Сайт вернул документ другого формата.")
    try:
        parser = html.HTMLParser(
            encoding=html_encoding(resource), no_network=True, remove_comments=True
        )
        page = html.document_fromstring(resource.data, parser=parser)
    except (ValueError, LookupError, etree.LxmlError):
        raise Unavailable(NO_TEXT) from None
    return page


def extract(resource: Resource) -> Article:
    page = parse_page(resource)
    password = any(
        node.get("type", "").lower() == "password" for node in page.iter("input")
    )
    meta = {
        (m.get("property") or m.get("name") or "").lower(): plain(m.get("content", ""))
        for m in page.iter("meta")
    }
    title = meta.get("og:title") or page.findtext(".//title", "")
    clean(page)
    main = next(
        (node for tag in ("article", "main", "body") for node in page.iter(tag)), page
    )
    heading = main.find(".//h1")
    if heading is not None:
        title = heading.text_content() or title
        heading.drop_tree()
    text = plain(main.text_content())
    login_heading = main.tag != "article" and re.fullmatch(
        r"вход|авторизация|sign in|log ?in", plain(title), re.IGNORECASE
    )
    credentials = re.search(
        r"(?:введите|укажите|enter).{0,60}(?:пароль|password)", text, re.IGNORECASE
    )
    gated = re.search(
        r"(?:войдите|авторизуйтесь).{0,60}(?:чтобы|для чтения|в аккаунт)|(?:sign in|log ?in) (?:to |required)|требуется (?:вход|авторизация)",
        text,
        re.IGNORECASE,
    )
    if (
        (password and not text)
        or len(text) < 1000
        and (gated or (password and (login_heading or credentials)))
    ):
        raise Unavailable("Для чтения требуется вход на сайт.")
    if not text:
        raise Unavailable(NO_TEXT)
    fields = {
        "title": plain(title),
        "author": meta.get("author", "") or meta.get("article:author", ""),
        "site": meta.get("og:site_name", ""),
        "published": meta.get("article:published_time", "") or meta.get("date", ""),
        "final_url": resource.url,
    }
    return Article({k: v for k, v in fields.items() if v}, main)


def clean(page: html.HtmlElement) -> None:
    for node in list(page.iterdescendants()):
        if (
            node.tag
            in {
                "head",
                "script",
                "style",
                "nav",
                "footer",
                "aside",
                "form",
                "iframe",
                "svg",
                "noscript",
                "template",
                "button",
                "audio",
                "video",
                "object",
                "embed",
            }
            or node.get("hidden") is not None
            or node.get("aria-hidden") == "true"
            or NOISE.search(node.get("class", "") + " " + node.get("id", ""))
        ):
            node.drop_tree()
