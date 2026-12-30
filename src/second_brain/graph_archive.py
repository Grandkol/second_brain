"""Durable, owner-scoped journal and off-Vault originals for confirmed merges."""

import json
import os
from datetime import datetime
from difflib import SequenceMatcher, unified_diff
from functools import partial
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from second_brain import graph_attachments, graph_block
from second_brain.graph_merge import (
    Blocked,
    Plan,
    check_hidden,
    check_tasks,
    dependencies,
    guard,
)
from second_brain.graph_write import scope
from second_brain.privacy import open_folder
from second_brain.search_documents import scan
from second_brain.task_versions import Connection, TaskSession, remember
from second_brain.task_write import replace_document
from second_brain.tasks import parse_task
from second_brain.undo import remove_note
from second_brain.vault import private_directory, read_audio, read_document, store_audio


def directory(session: TaskSession, *, prefix: str = "") -> Path:
    vault = session.vault
    folder = Path(
        os.environ.get(
            prefix + "GRAPH_ARCHIVE_DIR", vault.parent / ".second-brain-merges"
        )
    )
    if (
        not folder.is_absolute()
        or ".." in folder.parts
        or folder.is_relative_to(vault)
        or vault.is_relative_to(folder)
    ):
        raise OSError("Archive overlaps Vault")
    return folder


def read(session: TaskSession, op: UUID, digest: str, *, prefix: str = "") -> Plan:
    try:
        with private_directory(directory(session, prefix=prefix)) as folder:
            data = read_audio(folder, op.hex)
        if sha256(data).hexdigest() != digest:
            raise ValueError
        return Plan(**json.loads(data))
    except (ValueError, OSError) as exc:
        raise Blocked(
            "Архив повреждён или недоступен. Восстановите архив из проверенной копии."
        ) from exc


def prepare(
    db: Connection,
    session: TaskSession,
    private: bool,
    op: UUID,
    plan: Plan,
    expires: datetime,
) -> None:
    try:
        with private_directory(directory(session)) as folder:
            store_audio(folder, op.hex, plan.encode())
    except OSError as exc:
        raise Blocked(
            "Не удалось создать закрытый архив вне Vault. Проверьте путь и права доступа."
        ) from exc
    read(session, op, plan.digest())
    db.execute(
        """INSERT INTO graph_merges(bot_id,owner_id,vault,private,operation,digest,nodes,state,expires)
                VALUES(%s,%s,%s,%s,%s,%s,%s,'installing',%s)""",
        (
            *scope(session),
            private,
            op,
            plan.digest(),
            [UUID(plan.primary), *(UUID(k) for k in plan.paths if k != plan.primary)],
            expires,
        ),
    )
    db.commit()


def status(
    db: Connection, session: TaskSession, private: bool, op: UUID
) -> tuple[str, str, datetime, int] | None:
    row = db.execute(
        """SELECT state,digest,expires,step FROM graph_merges
                   WHERE bot_id=%s AND owner_id=%s AND vault=%s AND private=%s AND operation=%s""",
        (*scope(session), private, op),
    ).fetchone()
    return (row[0], row[1], row[2], row[3]) if row else None


def verify(
    db: Connection,
    session: TaskSession,
    plan: Plan,
    expected: dict[str, str],
    private: bool,
) -> bool:
    snapshot = scan(db, session, merging=True)
    if any(
        open_folder(session.vault, Path(path)) != allowed
        for path, allowed in plan.folders.items()
    ):
        raise Blocked(
            "Изменился режим приватности папки. Проверьте доступ до продолжения."
        )
    check_hidden(session.vault, snapshot, plan)
    graph_attachments.verify(session.vault, plan.files, private, allow_missing=True)
    if (
        snapshot.incomplete
        or dependencies(db, session, snapshot, plan) != plan.dependencies
    ):
        return False
    for ref, version in plan.references.items():
        doc = snapshot.documents.get(UUID(ref))
        if not doc or doc.private != private or doc.version != version:
            return False
    for key, path in plan.paths.items():
        doc = snapshot.documents.get(UUID(key))
        if key not in expected:
            if doc or os.path.lexists(session.vault / path):
                return False
        elif (
            not doc
            or doc.path != Path(path)
            or doc.private != private
            or read_document(session.vault, doc.path) != expected[key].encode()
        ):
            return False
    return True


def undo_text(before: str, after: str, current: str) -> str:
    if current == after:
        return before
    left, base, right = before.split("\n"), after.split("\n"), current.split("\n")
    # Replay only edits wholly inside unmodified regions of the original.
    spans = SequenceMatcher(None, base, left, autojunk=False).get_matching_blocks()
    changes = SequenceMatcher(None, base, right, autojunk=False).get_opcodes()
    for tag, i, j, k, l in reversed(changes):
        if tag == "equal":
            continue
        if i == j == len(base):
            left.extend(right[k:l])
            continue
        if i == j == 0:
            left[:0] = right[k:l]
            continue
        for start, dest, size in spans:
            if (
                size
                and start <= i <= j <= start + size
                and (i != j or start < i < start + size)
            ):
                left[dest + i - start : dest + j - start] = right[k:l]
                break
        else:
            diff = "\n".join(
                unified_diff(
                    base, right, "После объединения", "Сейчас", n=0, lineterm=""
                )
            )
            raise Blocked(
                "Есть изменения в тех же строках. Сохраните правку отдельно и верните прежние строки для отмены либо оставьте результат.\n"
                + diff[:1500]
            )
    return "\n".join(left)


def recovery(
    db: Connection,
    session: TaskSession,
    private: bool,
    op: UUID,
    plan: Plan,
    *,
    partial_install: bool,
) -> None:
    present = os.path.lexists(session.vault / plan.paths[plan.other])
    if partial_install and present:
        plan.after[plan.other] = plan.before[plan.other]
    elif present:
        raise Blocked(
            "Путь второй записи занят. Переместите новый файл или оставьте результат."
        )
    snapshot = scan(db, session, merging=True)
    if snapshot.incomplete or not present and UUID(plan.other) in snapshot.documents:
        raise Blocked("Проверьте конфликт UUID, версии и приватность.")
    if dependencies(db, session, snapshot, plan) != plan.dependencies:
        raise Blocked(
            "Изменились зависимые записи. Сверьте новые ссылки в Obsidian, затем повторите отмену."
        )
    for ref in plan.references:
        doc = snapshot.documents.get(UUID(ref))
        if not doc or doc.private != private:
            raise Blocked("Проверьте доступ и связанные записи.")
        plan.references[ref] = doc.version
    for key, installed in plan.after.items():
        doc = snapshot.documents.get(UUID(key))
        if not doc or doc.private != private or str(doc.path) != plan.paths[key]:
            raise Blocked("Изменился путь или приватность. Сверьте записи до отмены.")
        raw = read_document(session.vault, doc.path).decode()
        if not partial_install or raw != plan.before[key]:
            plan.before[key] = undo_text(plan.before[key], installed, raw)
        plan.after[key] = raw
    if not verify(db, session, plan, plan.after, private):
        raise Blocked("Изменились файлы. Сверьте версии до отмены.")
    check_tasks(db, session, plan, plan.after)
    reversal = uuid4()
    with private_directory(directory(session)) as folder:
        store_audio(folder, reversal.hex, plan.encode())
    read(session, reversal, plan.digest())
    db.execute(
        "UPDATE graph_merges SET state='restoring',step=0,reversal=%s,reverse_digest=%s WHERE operation=%s",
        (reversal, plan.digest(), op),
    )
    db.commit()


def publish(
    db: Connection,
    session: TaskSession,
    plan: Plan,
    after: dict[str, str],
    reverse: bool,
) -> None:
    owner = scope(session)
    db.execute(
        """UPDATE graph_cards SET status=%s WHERE bot_id=%s AND owner_id=%s AND vault=%s AND card=%s AND status=%s""",
        (
            "installed" if reverse else "merged",
            *owner,
            UUID(plan.other),
            "merged" if reverse else "installed",
        ),
    )
    entries = {
        item.identifier: (UUID(key), item)
        for key, text in after.items()
        for line in graph_block.split(text.replace("\r\n", "\n"))[1]
        if (item := graph_block.parse(line))
    }
    ids = list(map(UUID, plan.paths))
    for op, line, status in db.execute(
        """SELECT operation,line,status FROM graph_operations
        WHERE bot_id=%s AND owner_id=%s AND vault=%s AND carrier=ANY(%s) AND status IN ('installed','merged')""",
        (*owner, ids),
    ).fetchall():
        old = graph_block.parse(line)
        if not old:
            continue
        if old.identifier in entries:
            carrier, item = entries[old.identifier]
            db.execute(
                """UPDATE graph_operations SET status='installed',carrier=%s,path=%s,line=%s,source=%s,target=%s WHERE operation=%s""",
                (
                    carrier,
                    plan.paths[str(carrier)],
                    item.render(),
                    *item.endpoints(carrier),
                    op,
                ),
            )
        elif status == "installed" and not reverse:
            db.execute(
                "UPDATE graph_operations SET status='merged' WHERE operation=%s", (op,)
            )
    db.execute(
        """DELETE FROM graph_imported WHERE bot_id=%s AND owner_id=%s AND vault=%s AND carrier=ANY(%s)""",
        (*owner, ids),
    )


def execute(
    db: Connection,
    session: TaskSession,
    private: bool,
    op: UUID,
    now: datetime,
    *,
    undo: bool = False,
) -> str:
    row = status(db, session, private, op)
    if not row:
        raise Blocked("Операция недоступна.")
    state, digest, expires, step = row
    if state == "undone" or (state == "installed" and not undo):
        return state
    if undo and now >= expires and state == "installed":
        raise Blocked("Срок отмены истёк. Прошло 90 дней.")
    plan = read(session, op, digest)
    if state == "installed" or state == "installing" and undo:
        guard(db, session, plan)
        recovery(db, session, private, op, plan, partial_install=state == "installing")
        state, step = "restoring", 0
    elif state == "restoring":
        reverse_archive = db.execute(
            "SELECT reversal,reverse_digest FROM graph_merges WHERE operation=%s", (op,)
        ).fetchone()
        assert reverse_archive
        plan = read(session, reverse_archive[0], reverse_archive[1])
    reverse = state == "restoring"
    graph_attachments.verify(session.vault, plan.files, private, restoring=reverse)
    before, after = (plan.after, plan.before) if reverse else (plan.before, plan.after)
    order = [
        plan.primary,
        *[k for k in plan.paths if k not in (plan.primary, plan.other)],
        plan.other,
    ]
    if reverse:
        order.reverse()
    expected = before.copy()
    for i, key in enumerate(order):
        previous = expected.copy()
        path = Path(plan.paths[key])
        if key in after:
            expected[key] = after[key]
        else:
            expected.pop(key)
        if i < step:
            continue
        guard(db, session, plan)
        graph_attachments.verify(session.vault, plan.files, private)
        installed = verify(db, session, plan, expected, private)
        check_tasks(
            db, session, plan, previous, installed=expected if installed else None
        )
        if not installed:
            if not verify(db, session, plan, previous, private):
                raise Blocked(
                    "Запись приостановлена. Проверьте версии и восстановите показанные файлы."
                )
            if key not in after:
                remove_note(
                    session.vault, path, before[key].encode(), "." + op.hex + ".tmp"
                )
            else:
                replace_document(
                    session.vault,
                    path,
                    before[key].encode() if key in before else None,
                    after[key].encode(),
                    authorize=partial(verify, db, session, plan, previous, private),
                )
        if not verify(db, session, plan, expected, private):
            raise Blocked("Не удалось проверить результат. Сверьте версии.")
        if key in plan.tasks:
            task = parse_task(path, expected[key].encode())
            remember(db, (*session[2:], task.id), task, local_edit=True)
            db.execute(
                """UPDATE task_actions SET version=%s WHERE bot_id=%s AND owner_id=%s AND task_id=%s AND path=%s AND version=%s
                     AND NOT finished AND clicked IS NULL AND decision IS NULL
                     AND action IN ('open','completed','snooze','snooze15','reschedule','reminders','confirm_cancel')""",
                (
                    task.version,
                    *session[2:],
                    task.id,
                    str(path),
                    sha256(previous[key].encode()).hexdigest(),
                ),
            )
        db.execute("UPDATE graph_merges SET step=%s WHERE operation=%s", (i + 1, op))
        db.commit()
    guard(db, session, plan)
    if not verify(db, session, plan, after, private):
        raise Blocked("Не удалось проверить результат. Сверьте версии.")
    graph_attachments.verify(session.vault, plan.files, private)
    publish(db, session, plan, after, reverse)
    state = "undone" if reverse else "installed"
    versions = {
        "primary": plan.primary,
        "other": plan.other,
        "installed": {k: sha256(raw.encode()).hexdigest() for k, raw in after.items()},
    }
    db.execute(
        "UPDATE graph_merges SET state=%s, archive_versions=%s WHERE operation=%s",
        (state, Jsonb(versions), op),
    )
    db.commit()
    return state
