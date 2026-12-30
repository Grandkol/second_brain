"""One polling lease per bot. Keep registration and Telegram acknowledgement ordered."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

import psycopg
from aiogram import Bot
from aiogram.client.session.middlewares.base import NextRequestMiddlewareType
from aiogram.methods import SendMessage, TelegramMethod
from aiogram.methods.base import Response, TelegramType
from aiogram.types import Message, Update

from second_brain.archive_paths import read_file
from second_brain.archive_registry import guard, identity
from second_brain.task_versions import Connection, TaskSession


@dataclass
class Receiver:
    db: Connection
    session: TaskSession
    offset: int | None
    archive: bool
    floor: int
    received_at: datetime | None = None
    incoming: int = 0
    pending_pair: tuple[str, str | None, str, str] | None = None

    def connected(self) -> None:
        if self.pending_pair is None:
            return
        if (
            storage(self.session) != self.pending_pair
            or guard(self.session.vault).is_dir()
        ):
            raise ValueError("Vault changed during startup")
        self.db.execute(
            """INSERT INTO polling(bot_id,owner_id,vault,folder,journal,merges) VALUES (%s,%s,%s,%s,%s,%s)
               ON CONFLICT(bot_id,owner_id) DO UPDATE SET folder=excluded.folder""",
            (*self.session[2:], *self.pending_pair),
        )
        self.pending_pair = None

    def poll_offset(self, now: datetime) -> int | None:
        # Telegram retains updates for at most 24 hours and may renumber after
        # a week. Stop sending the old offset well inside that gap, including
        # for pre-migration rows whose age is unknown. Keep the durable boundary
        # until we have actually processed an update in the new sequence.
        if self.received_at is None or now - self.received_at >= timedelta(days=2):
            self.offset = None
        return self.offset

    def acknowledge(self, number: int) -> None:
        if self.offset is None or number >= self.offset:
            self.db.execute(
                """UPDATE polling SET next_update=%s,received_at=%s,receiving=false,last_message=greatest(last_message,%s)
                   WHERE bot_id=%s AND owner_id=%s""",
                (number + 1, self.received_at, self.incoming, *self.session[2:]),
            )
            self.offset = number + 1
            self.floor = max(self.floor, self.incoming)

    def accept(self, update: Update, received_at: datetime) -> bool:
        if self.offset is None or update.update_id >= self.offset:
            self.received_at = received_at
            message = update.message
            self.incoming = (
                message.message_id
                if message and message.chat.id == self.session.owner_id
                else 0
            )
            if (
                self.archive or self.offset is None
            ) and 0 < self.incoming <= self.floor:
                self.acknowledge(update.update_id)
                return False
            self.db.execute(
                "UPDATE polling SET receiving=true WHERE bot_id=%s AND owner_id=%s",
                self.session[2:],
            )
        if not self.archive:
            return True
        if self.offset is not None and update.update_id < self.offset:
            return False
        if update.callback_query:
            origin = update.callback_query.message
            if (
                not origin
                or not self.db.execute(
                    "SELECT 1 FROM receiver_buttons WHERE message_id=%s",
                    (origin.message_id,),
                ).fetchone()
            ):
                self.acknowledge(update.update_id)
                return False
        return True

    async def sending(
        self,
        make_request: NextRequestMiddlewareType[TelegramType],
        bot: Bot,
        method: TelegramMethod[TelegramType],
    ) -> Response[TelegramType]:
        # A network error after sending is indistinguishable from delivery.
        if self.archive and isinstance(method, SendMessage):
            self.db.execute("UPDATE polling SET attempted=true")
        answer = await make_request(bot, method)
        if (
            self.archive
            and isinstance(method, SendMessage)
            and isinstance(answer, Message)
        ):
            self.db.execute(
                "INSERT INTO receiver_buttons VALUES (%s) ON CONFLICT DO NOTHING",
                (answer.message_id,),
            )
        return answer


def lock(db: Connection, bot_id: int) -> None:
    if db.execute(
        "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
        (f"receiver:{bot_id}",),
    ).fetchone() != (True,):
        raise ValueError("Receiver still running")


def initialize(db: Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS polling(
        bot_id bigint,owner_id bigint,vault text,folder text,next_update bigint,
        last_message bigint NOT NULL DEFAULT 0, journal text,merges text,attempted boolean NOT NULL DEFAULT false,
        receiving boolean NOT NULL DEFAULT false, enabled boolean NOT NULL DEFAULT true, PRIMARY KEY(bot_id,owner_id));
        ALTER TABLE polling ADD COLUMN IF NOT EXISTS received_at timestamptz;
        CREATE TABLE IF NOT EXISTS receiver_buttons(message_id bigint PRIMARY KEY)""")


def storage(
    session: TaskSession, *, prefix: str = ""
) -> tuple[str, str | None, str, str]:
    from second_brain.archive_ledger import stores

    try:
        folder = identity(session.vault)
    except FileNotFoundError:
        # A legacy receiver can register input during a storage outage.
        folder = None
    journal, merges = stores(session, prefix=prefix)
    return str(session.vault), folder, str(journal), str(merges)


@contextmanager
def lease(session: TaskSession, bot: Bot) -> Iterator[Receiver]:
    with psycopg.connect(session.database, autocommit=True) as db:
        lock(db, session.bot_id)
        initialize(db)
        row = db.execute(
            "SELECT vault,folder,journal,merges,next_update,last_message,received_at FROM polling WHERE bot_id=%s AND owner_id=%s",
            session[2:],
        ).fetchone()
        if db.execute("SELECT 1 FROM polling WHERE NOT enabled").fetchone():
            raise ValueError("Receiver retired")
        archive = db.execute("SELECT to_regclass('archive_binding')").fetchone() != (
            None,
        )
        if guard(session.vault).is_dir() != archive:
            raise ValueError("Wrong archive database")
        if archive:
            from second_brain.archive_analysis import active
            from second_brain.archive_ledger import check_journal
            from second_brain.archive_registry import bound

            if not row or not row[4] or not active(db, session):
                raise ValueError("Inactive archive")
            manifest = bound(db, session)
            for entry in manifest["files"]:
                if (
                    entry["kind"] == "marker"
                    and sha256(
                        read_file(session.vault, Path(entry["target"]))
                    ).hexdigest()
                    != entry["result"]
                ):
                    raise ValueError("Check privacy markers")
        pair = storage(session)
        if row and (
            row[0] != pair[0] or row[1] and row[1] != pair[1] or row[2:4] != pair[2:]
        ):
            raise ValueError("Wrong Vault")
        if archive:
            with db.transaction():
                check_journal(db, session, recover=True)
        receiver = Receiver(
            db,
            session,
            row[4] if row else None,
            archive,
            row[5] if row else 0,
            received_at=row[6] if row else None,
        )
        if not row or not row[1]:
            receiver.pending_pair = pair
        bot.session.middleware.register(receiver.sending)
        try:
            yield receiver
        finally:
            bot.session.middleware.unregister(receiver.sending)
