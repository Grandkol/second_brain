"""Plan a two-document merge against one verified Vault snapshot."""

import json
import os
import re
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from urllib.parse import unquote
from uuid import UUID

from second_brain import (
    graph,
    graph_attachments,
    graph_block,
    graph_entities,
    knowledge,
)
from second_brain.privacy import open_folder
from second_brain.search_documents import Document, Snapshot, prose_lines
from second_brain.task_versions import Connection, TaskSession, head
from second_brain.task_write import patch_header
from second_brain.tasks import frontmatter, parse_task
from second_brain.vault import read_document, walk_active


class Blocked(ValueError):
    """A reason safe to show to the owner."""


@dataclass
class Plan:
    primary: str
    other: str
    paths: dict[str, str] = field(default_factory=dict)
    before: dict[str, str] = field(default_factory=dict)
    after: dict[str, str] = field(default_factory=dict)
    dependencies: list[str] = field(default_factory=list)
    tasks: list[str] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)
    references: dict[str, str] = field(default_factory=dict)
    folders: dict[str, bool] = field(default_factory=dict)

    def encode(self) -> bytes:
        return json.dumps(vars(self), ensure_ascii=False).encode()

    def digest(self) -> str:
        return sha256(self.encode()).hexdigest()

    def describe(self) -> str:
        lines = [
            "Предпросмотр · основной UUID и путь сохранятся. Оба оригинала уйдут в закрытый архив на 90 дней.",
            self.paths[self.primary],
            self.after[self.primary],
            "Вторая запись исчезнет из выдачи",
            self.paths[self.other],
            "Вложения",
            *self.files,
            "Входящие ссылки",
        ]
        for key in self.after:
            if key != self.primary:
                lines.extend([self.paths[key], self.before[key], "→", self.after[key]])
        return "\n".join(lines)


# Merges must protect incoming embeds too, although embeds are not graph edges.
REFERENCE = re.compile(
    r"(?<![\\!])!?(?:\[\[([^\]|#\n]+)(?:[#|][^\]\n]*)?\]\]"
    r"|\[[^\]\n]*\]\([ \t]*<?((?:[^()#>\n]|\([^()\n]*\))+?)"
    r"(?:#[^>\n)]*)?>?(?:[ \t]+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^()\n]*\)))?[ \t]*\))"
)


def incoming_address(match: re.Match[str], path: Path) -> str:
    if match[1]:
        return graph.canonical(match[1]).removesuffix(".md")
    raw = unquote(re.sub(r"\\([()])", r"\1", match[2]))
    if re.match(r"[a-zA-Z]+:|//", raw):
        return ""
    target = os.path.normpath(path.parent / raw) if not raw.startswith("/") else raw[1:]
    return graph.canonical(target).removesuffix(".md")


def redirect(
    text: str,
    names: graph.Names,
    primary: Document,
    other: Document,
    *,
    path: Path = Path(),
    own: bool = False,
) -> str:
    def replace(m: re.Match[str]) -> str:
        hits = names.get(incoming_address(m, path), set())
        if other.id not in hits and not (own and primary.id in hits):
            return m[0]
        if len(hits) != 1:
            raise Blocked("Входящая ссылка неоднозначна. Уточните путь в Obsidian.")
        if own:
            return m[0][2:-2].split("|")[-1]
        if m[1]:
            replacement = str(primary.path.with_suffix(""))
            index = 1
        else:
            replacement = os.path.relpath(primary.path, path.parent)
            replacement = re.sub(
                r"[ %()#<>]", lambda m: f"%{ord(m[0]):02X}", replacement
            )
            index = 2
        return (
            m[0][: m.start(index) - m.start()]
            + replacement
            + m[0][m.end(index) - m.start() :]
        )

    # Keep offsets and newlines intact, including indented or fenced examples.
    parts = []
    cursor = 0
    for start, line in prose_lines(text):
        while start < len(text) and text[start] == " ":
            start += 1
        parts.append(text[cursor:start])
        chunks = re.split(r"((?P<ticks>`+).*?(?P=ticks))", line)
        parts.append(
            "".join(
                REFERENCE.sub(replace, c) if i % 3 == 0 else c if i % 3 == 1 else ""
                for i, c in enumerate(chunks)
            )
        )
        cursor = start + len(line)
    return "".join(parts) + text[cursor:]


def material(doc: Document) -> bool:
    return doc.kind in {"article", "forward", "bookmark"}


def prior(doc: Document) -> list[dict[str, object]]:
    records = doc.fields.get("sb_merged", [])
    if not isinstance(records, list) or not all(
        isinstance(item, dict) for item in records
    ):
        raise Blocked("Проверьте происхождение предыдущего объединения.")
    return records


def incoming(
    doc: Document, names: graph.Names, primary: Document, other: Document
) -> dict[str, object]:
    changes: dict[str, object] = {}
    link = f"[[{primary.path.with_suffix('')}]]"

    def moved(ref: object, key: object) -> bool:
        old = str(ref or "")
        if str(key) != str(other.id) and redirect(old, names, primary, other) == old:
            return False
        if graph.resolve(names, old, key) != other.id:
            raise Blocked("Проверьте неоднозначную входящую ссылку и UUID.")
        return True

    if moved(doc.fields.get("source_link"), doc.fields.get("source_id")):
        changes.update(source_link=link, source_id=str(primary.id))
        if (
            doc.kind == "task"
            and material(other)
            and "sb_original_source" not in doc.fields
        ):
            changes["sb_original_source"] = str(other.id)
    pairs = graph.project_pairs(doc)
    if pairs is None:
        raise Blocked("Проверьте список проектов и UUID.")
    new_ids = []
    new_links = []
    moved_project = False
    has_primary = False
    for key, ref in pairs:
        if moved(ref, key):
            moved_project = True
            ref, key = link, str(primary.id)
        if graph.resolve(names, str(ref), key) == primary.id:
            if has_primary:
                continue
            has_primary = True
        new_ids.append(key)
        new_links.append(ref)
    if moved_project:
        if doc.fields.get("project_ids"):
            changes["project_ids"] = new_ids
        if doc.fields.get("projects"):
            changes["projects"] = new_links
    return changes


def rewrite_body(
    doc: Document,
    body: str,
    names: graph.Names,
    primary: Document,
    other: Document,
    *,
    own: bool = False,
) -> str:
    if (
        graph_block.START not in body
        and not doc.relations
        and "<!-- sb:1 " not in body
        and not (own and other.relations)
    ):
        return redirect(body, names, primary, other, path=doc.path, own=own)
    newline = "\r\n" if "\r\n" in body else "\n"
    first, marker, rest = body.partition(graph_block.START)
    block, end, last = rest.partition(graph_block.END)
    if marker and (
        not end
        or not (block + end)
        .replace("\r\n", "\n")
        .startswith(graph_block.HEADER.removeprefix(graph_block.START))
        or graph_block.START in rest
    ):
        raise Blocked("Проверьте изменённый вручную блок связей.")
    address = f"[[{primary.path.with_suffix('')}]]"
    entries: dict[tuple[UUID, UUID, str, str, str], str] = {}
    for line in doc.relations + (other.relations if own else ()):
        item = graph_block.parse(line)
        if (
            not item
            or graph.resolve(names, item.link, item.other) != item.other
            or item.source
            and graph.resolve(names, item.from_link, item.source) != item.source
        ):
            raise Blocked("Проверьте адрес и UUID в блоке связей.")
        if item.other == other.id:
            item = item._replace(other=primary.id, link=address)
        if item.source == other.id:
            item = item._replace(source=primary.id, from_link=address)
        source, target = item.endpoints(doc.id)
        if source != target:
            entries.setdefault(
                (source, target, item.kind, item.basis, item.origin), item.render()
            )
    header = (
        graph_block.HEADER
        + "".join(line + "\n" for line in entries.values())
        + graph_block.END
    )
    return (
        redirect(first, names, primary, other, path=doc.path, own=own)
        + ("" if marker else newline * 2)
        + header.replace("\n", newline)
        + redirect(last, names, primary, other, path=doc.path, own=own)
    )


def rewritten(
    doc: Document, raw: str, names: graph.Names, primary: Document, other: Document
) -> str:
    props = incoming(doc, names, primary, other)
    if props:
        raw = patch_header(raw.encode(), props, keep_comments=True).decode()
    prefix, separator, body = raw.partition(
        "\r\n---\r\n" if raw.partition("\n")[0].endswith("\r") else "\n---\n"
    )
    return prefix + separator + rewrite_body(doc, body, names, primary, other)


def membership(
    primary: Document, other: Document, names: graph.Names, snapshot: Snapshot
) -> dict[str, object]:
    changes: dict[str, object] = {}
    projects: dict[UUID, str] = {}
    for doc in (primary, other):
        pairs = graph.project_pairs(doc)
        if pairs is None:
            raise Blocked("Проверьте ссылки на проекты.")
        for key, link in pairs:
            target = graph.resolve(names, link, key)
            if (
                not target
                or target not in snapshot.documents
                or (link and graph.resolve(names, link) != target)
            ):
                raise Blocked(
                    "Уточните ссылку на проект и запросите новый предпросмотр."
                )
            project = snapshot.documents[target]
            if project.private != primary.private or project.kind not in {
                "project",
                "note",
            }:
                raise Blocked("Проверьте тип проекта и режим приватности.")
            if target not in (primary.id, other.id):
                projects.setdefault(
                    target, link or f"[[{project.path.with_suffix('')}]]"
                )
    if any(
        k in a.fields for a in (primary, other) for k in ("project_ids", "projects")
    ):
        changes.update(
            projects=list(projects.values()), project_ids=list(map(str, projects))
        )
    if (
        other.id in primary.sources
        or primary.id in other.sources
        or (other.sources and primary.sources and other.sources != primary.sources)
    ):
        raise Blocked("Проверьте исходные связи. Источники записей несовместимы.")
    if other.sources and not primary.sources:
        if len(other.sources) > 1:
            raise Blocked("Нельзя однозначно перенести источник.")
        source = snapshot.documents[other.sources[0]]
        if source.private != primary.private:
            raise Blocked("Проверьте приватность источника.")
        changes.update(
            source_id=str(source.id), source_link=f"[[{source.path.with_suffix('')}]]"
        )
    return changes


def combined(
    primary: Document,
    other: Document,
    raw: str,
    names: graph.Names,
    other_body: str,
    snapshot: Snapshot,
) -> str:
    changes = membership(primary, other, names, snapshot)
    if other.fields.get("private"):
        changes["private"] = True
    for key in ("tags", "categories", *graph_entities.GROUPS, "aliases"):
        if key in other.fields:
            values: list[object] = []
            for doc in (primary, other):
                v = doc.fields.get(key, [])
                values.extend(v if isinstance(v, list) else [v])
            changes[key] = list(dict.fromkeys(values))
    if graph_entities.kind(primary):
        changes["aliases"] = list(
            dict.fromkeys(
                [
                    *graph_entities.values(primary, "aliases"),
                    *graph_entities.values(other, "aliases"),
                    other.title,
                ]
            )
        )
    record = {
        k: v
        for k, v in other.fields.items()
        if k not in {*changes, "sb_merged", "private"}
    }
    changes["sb_merged"] = [
        *prior(primary),
        *prior(other),
        json.loads(json.dumps(record, default=str)),
    ]
    raw = patch_header(raw.encode(), changes, keep_comments=True).decode()
    prefix, separator, body = raw.partition(
        "\r\n---\r\n" if raw.partition("\n")[0].endswith("\r") else "\n---\n"
    )
    body = rewrite_body(primary, body, names, primary, other, own=True)
    addition = redirect(other_body, names, primary, other, own=True)

    def provenance(doc: Document) -> str:
        return f"{doc.title} · {doc.id} · {doc.fields.get('saved_at', doc.fields.get('created', 'дата не указана'))} · {doc.url}"

    extra = (
        "\n\n## Объединение\n\n"
        + provenance(primary)
        + "\n\n"
        + provenance(other)
        + "\n\n"
    )
    if addition.strip() != body.strip():
        extra += addition
    return (
        prefix
        + separator
        + body
        + (extra.replace("\n", "\r\n") if "\r" in separator else extra)
    )


def check_hidden(vault: Path, snapshot: Snapshot, plan: Plan) -> None:
    visible = {doc.path for doc in snapshot.documents.values()}
    path = Path(plan.paths[plan.other])
    addresses = {graph.canonical(path.stem), graph.canonical(str(path.with_suffix("")))}
    for root, dirs, names in walk_active(vault):
        dirs[:] = [d for d in dirs if d not in (".trash", ".obsidian", ".stfolder")]
        for name in names:
            relative = (root / name).relative_to(vault)
            if relative.suffix.lower() != ".md" or relative in visible:
                continue
            raw = read_document(vault, relative)
            compact = raw.lower().replace(b"-", b"")
            if any(UUID(key).hex.encode() in compact for key in plan.paths):
                try:
                    fields, _ = frontmatter(raw)
                    key = str(UUID(str(fields["id"])))
                except knowledge.INVALID:
                    raise Blocked(
                        "Проверьте UUID и ссылки в файлах вне поиска."
                    ) from None
                if key in plan.paths or UUID(plan.other).hex.encode() in compact:
                    raise Blocked("Проверьте UUID и ссылки в файлах вне поиска.")
            if any(
                incoming_address(m, relative) in addresses
                for m in REFERENCE.finditer(raw.decode())
            ):
                raise Blocked("Проверьте входящие ссылки в файлах вне поиска.")


def dependencies(
    db: Connection, session: TaskSession, snapshot: Snapshot, plan: Plan
) -> list[str]:
    names = graph.addresses(snapshot)
    targets = {UUID(plan.primary), UUID(plan.other)}
    for target in targets:
        path = Path(plan.paths[str(target)])
        for address in (path.stem, str(path.with_suffix(""))):
            names.setdefault(graph.canonical(address), set()).add(target)
    bindings: dict[UUID, dict[str, str]] = dict(
        db.execute(
            """SELECT node, bindings FROM graph_nodes
        WHERE bot_id=%s AND owner_id=%s AND vault=%s AND bindings <> '{}'::jsonb""",
            (*session[2:], str(session.vault)),
        )
    )
    for key, previous in bindings.items():
        doc = snapshot.documents.get(key)
        if not doc:
            continue
        for link, identifier in previous.items():
            if link not in doc.body:
                continue
            bound = UUID(identifier)
            current = graph.resolve(names, link)
            if bound != current and (bound in targets or current in targets):
                raise Blocked(
                    "Проверьте ссылку и прежний UUID после переименования в Obsidian."
                )
    return sorted(
        str(d.id)
        for d in snapshot.documents.values()
        if str(d.id) not in plan.paths
        and (
            targets.intersection(d.sources)
            or any(
                targets.intersection(names.get(incoming_address(m, d.path), set()))
                for m in REFERENCE.finditer(d.body)
            )
            or any(
                edge.source in targets or edge.target in targets
                for edge in graph.evidence(d, names, bindings.get(d.id, {}), {})
            )
        )
    )


def guard(db: Connection, session: TaskSession, plan: Plan) -> None:
    from second_brain.search_index import lock_key

    if db.execute(
        "SELECT pg_try_advisory_xact_lock_shared(hashtextextended(%s,1))",
        (lock_key(session),),
    ).fetchone() != (True,):
        raise Blocked("Дождитесь завершения обслуживания.")
    ids = sorted(map(UUID, plan.paths))
    for key in ids:
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(key),))
    db.execute(
        "SELECT note_id FROM article_jobs WHERE note_id=ANY(%s) ORDER BY note_id FOR UPDATE",
        (ids,),
    )
    if (
        knowledge.waiting_sources(db, session).intersection(ids)
        or db.execute(
            """SELECT 1 FROM source_revisions WHERE note_id=ANY(%s) AND state IN ('queued','fetching','publishing','resume','review','scope')""",
            (ids,),
        ).fetchone()
    ):
        raise Blocked("Завершите обновление источника и запросите новый предпросмотр.")


def build(
    db: Connection,
    session: TaskSession,
    snapshot: Snapshot,
    primary: Document,
    other: Document,
) -> Plan:
    if (
        primary.private != other.private
        or primary.id == other.id
        or graph_entities.kind(primary) != graph_entities.kind(other)
    ):
        raise Blocked("У записей разные типы карточек или режимы приватности.")
    if material(primary) != material(other) or (
        material(primary)
        and (primary.kind != "forward" or other.kind != "forward")
        and not set(graph_entities.family(primary)).intersection(
            graph_entities.family(other)
        )
    ):
        raise Blocked("Выберите совместимые версии одного источника.")
    if snapshot.incomplete:
        raise Blocked("Проверьте конфликт UUID, недоступные файлы или спорные ссылки.")
    names = graph.addresses(snapshot)
    if graph.resolve(names, f"[[{primary.path.with_suffix('')}]]") != primary.id:
        raise Blocked("Путь к основной записи неоднозначен.")
    p, q = str(primary.id), str(other.id)
    plan = Plan(p, q)
    try:
        graph_attachments.collect(session.vault, primary, primary.path, plan.files)
        other_body = graph_attachments.collect(
            session.vault, other, primary.path, plan.files
        )
    except knowledge.INVALID as exc:
        raise Blocked(
            "Проверьте доступ, пути и версии вложений. Файлы не изменены."
        ) from exc
    for doc in sorted(snapshot.documents.values(), key=lambda d: d.path):
        key = str(doc.id)
        if other.id in doc.sources and str(doc.fields.get("source_id", "")) != q:
            raise Blocked(
                "Есть зависимый ответ Telegram. Входящую ссылку нельзя перенести."
            )
        if (
            key not in (p, q)
            and not incoming(doc, names, primary, other)
            and not any(q in row for row in doc.relations)
            and not any(
                other.id in names.get(incoming_address(m, doc.path), set())
                for m in REFERENCE.finditer(doc.body)
            )
        ):
            continue
        data = read_document(session.vault, doc.path)
        if sha256(bytes(doc.path) + b"\0" + data).hexdigest() != doc.version:
            raise Blocked("Запись изменилась. Запросите новый предпросмотр.")
        raw = data.decode()
        if doc.kind in {"note", "project"}:
            body = frontmatter(data)[1]
            if (
                graph_block.START in body
                or graph_block.END in body
                or "<!-- sb:1 " in body
            ) and (
                body.count(graph_block.START) != 1
                or body.count(graph_block.END) != 1
                or (
                    not doc.relations
                    and graph_block.HEADER + graph_block.END not in body
                )
                or not all(map(graph_block.parse, doc.relations))
            ):
                raise Blocked("Проверьте изменённый вручную блок связей.")

        if key == p:
            updated = combined(primary, other, raw, names, other_body, snapshot)
        elif key == q:
            updated = ""
        else:
            updated = rewritten(doc, raw, names, primary, other)
            if updated == raw:
                continue
        if doc.private != primary.private:
            raise Blocked("Входящие ссылки в другой области приватности.")
        if updated:
            frontmatter(updated.encode())
            if doc.kind == "task":
                parse_task(doc.path, updated.encode())
                plan.tasks.append(key)
            plan.after[key] = updated
        plan.before[key] = raw
        plan.paths[key] = str(doc.path)
        plan.folders[str(doc.path.parent)] = open_folder(session.vault, doc.path.parent)
    for doc in (primary, other):
        for edge in graph.evidence(doc, names, {}, {}):
            for target in (edge.source, edge.target):
                if str(target) in plan.paths:
                    continue
                linked = snapshot.documents.get(target)
                if not linked or linked.private != primary.private:
                    raise Blocked("Проверьте ссылки и режим приватности.")
                plan.references[str(target)] = linked.version
    check_hidden(session.vault, snapshot, plan)
    plan.dependencies = dependencies(db, session, snapshot, plan)
    guard(db, session, plan)
    check_tasks(db, session, plan, plan.before)
    return plan


def check_tasks(
    db: Connection,
    session: TaskSession,
    plan: Plan,
    expected: dict[str, str],
    *,
    installed: dict[str, str] | None = None,
) -> None:
    for key in plan.tasks:
        versions = {sha256(expected[key].encode()).hexdigest()}
        if installed is not None:
            # Sync may have seen the exact installed bytes before the journal commit.
            versions.add(sha256(installed[key].encode()).hexdigest())
        current = head(db, (*session[2:], UUID(key)))
        if (
            not current
            or current.conflict
            or current.path != plan.paths[key]
            or current.version not in versions
        ):
            raise Blocked("Сверьте версию задачи и дождитесь завершения синхронизации.")
