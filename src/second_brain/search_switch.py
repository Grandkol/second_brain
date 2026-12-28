"""Rebuild a local encoder's index before activating its revision."""

import os
import sys
from math import sumprod
from pathlib import Path

import psycopg

from second_brain import embeddings, search_index, search_vectors
from second_brain.local_model import PROFILES
from second_brain.search_documents import indexed_words, scan
from second_brain.task_versions import Connection, TaskSession
from second_brain.vault import walk_active


class SwitchError(ValueError):
    """Owner-safe reason to cancel the switch."""


def preflight(model: embeddings.Embeddings) -> None:
    passages = embeddings.vectors(
        model,
        [
            "После концерта медные трубы просушивают и защищают от коррозии.",
            "Clean and wax your skis before storage.",
        ],
        query=False,
    )
    for expected, text in enumerate(
        (
            "Prevent a trumpet from rusting",
            "Как ухаживать за лыжами перед хранением?",
            "Where do walruses live?",
        )
    ):
        (query,) = embeddings.vectors(model, [text], query=True)
        scores = [sumprod(query, p) for p in passages]
        if expected == len(passages):
            passed = max(scores) < model.threshold
        else:
            passed = (
                scores[expected] >= model.threshold
                and scores[expected] > scores[1 - expected]
            )
        if not passed:
            raise SwitchError("Модель не прошла проверку качества.")


def switch(session: TaskSession, name: str) -> None:
    try:
        rebuild(session, name)
    except embeddings.Unavailable:
        raise SwitchError("Локальная модель недоступна.") from None


def revision(db: Connection, session: TaskSession) -> tuple[object, ...]:
    # Compare file identities and policy inputs without reading Markdown or
    # resolving reply chains under the handover lock.
    files = {}
    for folder, dirs, names in walk_active(session.vault):
        for name in dirs + names:
            if name in dirs or name == ".private" or name.lower().endswith(".md"):
                path = folder / name
                stat = path.lstat()
                files[path] = stat.st_ino, stat.st_ctime_ns, stat.st_mtime_ns
    owner = session.bot_id, session.owner_id
    policies = db.execute(
        """SELECT c.note_id,c.xmin::text,f.message_id,f.xmin::text
           FROM telegram_captures c LEFT JOIN forward_parts f ON f.note_id=c.note_id
           WHERE c.bot_id=%s AND c.chat_id=%s""",
        owner,
    )
    conflicts = db.execute(
        """SELECT task_id FROM task_heads WHERE bot_id=%s AND owner_id=%s
           AND conflict IS NOT NULL""",
        owner,
    )
    return files, set(policies), set(conflicts)


def rebuild(session: TaskSession, name: str) -> None:
    owner = session.bot_id, session.owner_id
    with psycopg.connect(session.database, autocommit=True) as db:
        key = search_index.lock_key(session)
        if db.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,1))", (key,)
        ).fetchone() != (True,):
            raise SwitchError("Уже идёт смена модели.")
        row = db.execute(
            "SELECT active,previous FROM search_models WHERE bot_id=%s AND owner_id=%s",
            owner,
        ).fetchone()
        if not row:
            raise SwitchError("Сначала запустите бота с включённым поиском по смыслу.")
        active, previous = row
        if name == "rollback":
            if not previous:
                raise SwitchError("Нет предыдущей модели.")
            model = embeddings.resolve(previous)
        else:
            model = embeddings.profile(name)
        if model.key == active:
            return
        preflight(model)
        for _ in range(3):
            documents = search_index.refresh_words(session)
            if documents is None:
                raise SwitchError("Дождитесь фоновой сверки и повторите команду.")
            if not search_vectors.build(session, documents, model):
                continue
            before = revision(db, session)
            snapshot = scan(db, session)
            if snapshot.incomplete or snapshot.documents != documents:
                continue
            versions = {k: v.version for k, v in documents.items()}
            with db.transaction():
                db.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,)
                )
                if revision(db, session) != before:
                    continue
                if indexed_words(db, session) != versions:
                    continue
                if search_vectors.indexed(db, session, model.key) != versions:
                    continue
                db.execute(
                    """UPDATE search_models SET active=%s, previous=active
                       WHERE bot_id=%s AND owner_id=%s""",
                    (model.key, *owner),
                )
                return
        raise SwitchError("Индекс неполный или записи изменились.")


def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in (*PROFILES, "rollback"):
        raise SystemExit("Укажите профиль e5, minilm или rollback.")
    try:
        session = TaskSession(
            os.environ["TEST_DATABASE_URL"],
            Path(os.environ["TEST_VAULT_PATH"]),
            int(os.environ["TELEGRAM_BOT_ID"]),
            int(os.environ["TELEGRAM_OWNER_ID"]),
        )
        switch(session, sys.argv[1])
    except SwitchError as error:
        raise SystemExit(str(error)) from None
    except Exception:  # noqa: BLE001 - never expose local paths, SQL parameters or credentials
        raise SystemExit("Проверьте параметры, доступ к Vault и PostgreSQL.") from None
    print("Выбранная модель активна.")


if __name__ == "__main__":
    main()
