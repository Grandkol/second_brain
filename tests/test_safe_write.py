import asyncio
import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest
from aiogram import Bot

from second_brain.bot import create_dispatcher
from tests.disk import fail_directory_sync
from tests.test_capture import (
    OWNER,
    TEXT,
    TOKEN,
    assert_rejection,
    assert_saved_note,
    incoming,
)


@pytest.mark.parametrize("route", ["linked-parent", "linked-root", "traversal"])
def test_unsafe_vault_path_never_writes_outside(
    route: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "vault"
    target.mkdir()
    link = tmp_path / "link"
    if route == "linked-parent":
        link.symlink_to(outside, target_is_directory=True)
        vault = link / "vault"
    elif route == "linked-root":
        link.symlink_to(target, target_is_directory=True)
        vault = link
    else:
        link.mkdir()
        vault = link / ".." / "outside" / "vault"

    reply = assert_rejection(incoming(), vault, caplog, str(tmp_path))
    assert "Проверьте" in reply
    assert not list(target.iterdir())


def test_interrupted_write_stays_invisible_and_retry_publishes_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    existing = inbox / "original.md"
    existing.write_bytes(b"untouched")
    fsync = os.fsync

    def interrupt(fd: int) -> None:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            assert list(inbox.iterdir()) == [existing]
            raise OSError("disk-marker")
        fsync(fd)

    update = incoming()
    with patch("os.fsync", interrupt):
        reply = assert_rejection(update, tmp_path, caplog, "disk-marker")
    assert "Проверьте" in reply
    assert list(inbox.iterdir()) == [existing]
    assert existing.read_bytes() == b"untouched"

    bot = Bot(TOKEN)
    dispatcher = create_dispatcher(OWNER, tmp_path)
    with patch.object(bot.session, "make_request") as api:
        asyncio.run(dispatcher.feed_update(bot, update))
        api.assert_awaited_once()
        (note,) = set(inbox.iterdir()) - {existing}
        assert (
            api.await_args_list[0].args[1].text
            == f"Заметка сохранена на сервере\n{note.name}"
        )
    assert_saved_note(note, TEXT)
    assert existing.read_bytes() == b"untouched"


@pytest.mark.parametrize("directory", ["vault", "inbox"])
def test_failed_directory_sync_never_confirms_durability(
    directory: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    inbox = tmp_path / "Inbox"
    target = tmp_path if directory == "vault" else inbox
    with fail_directory_sync(target, OSError("directory-marker")):
        reply = assert_rejection(incoming(), tmp_path, caplog, "directory-marker")
    assert "Проверьте" in reply
    if directory == "vault":
        assert not list(inbox.iterdir())
    else:
        (note,) = inbox.iterdir()
        assert_saved_note(note, TEXT)


@pytest.mark.parametrize("linked", [False, True], ids=["foreign-id", "symlink"])
def test_name_collision_keeps_both_versions_for_review(
    linked: bool, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    inbox = vault / "Inbox"
    outside = tmp_path / "outside.md"
    foreign = b"---\nid: 019b34d1-38e2-7d61-b812-896fe59a1b02\n---\noriginal"
    link = os.link

    def collide(src: str, dst: str, *, dst_dir_fd: int) -> None:
        if dst.endswith(".md"):
            target = inbox / dst
            if linked:
                outside.write_bytes(foreign)
                target.symlink_to(outside)
            else:
                target.write_bytes(foreign)
        link(src, dst, dst_dir_fd=dst_dir_fd)

    with patch("os.link", collide):
        reply = assert_rejection(incoming(), vault, caplog, str(tmp_path))
    assert "Конфликт" in reply and "Сравните" in reply
    (original,) = inbox.glob("*.md")
    assert original.is_symlink() == linked
    assert original.read_bytes() == foreign
    assert outside.exists() == linked
    (candidate,) = inbox.glob(f".{original.name}.conflict")
    content = candidate.read_text(encoding="utf-8")
    assert content.endswith(f"\n---\n{TEXT}")
    assert f"id: {original.stem.removeprefix('20240101-000000-')}" in content


def test_permission_denied_has_safe_advice_and_no_fallback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.chdir(tmp_path)
    with patch("os.mkdir", side_effect=PermissionError("access-marker")):
        reply = assert_rejection(incoming(), vault, caplog, "access-marker")
    assert "прав" in reply and "Проверьте" in reply
    assert list(tmp_path.iterdir()) == [vault]
    assert not list(vault.iterdir())


@pytest.mark.parametrize("stage", ["before-link", "link", "conflict", "replaced"])
def test_directory_move_during_save_never_leaves_external_note(
    stage: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    vault = tmp_path / "parent" / "vault"
    inbox = vault / "Inbox"
    inbox.mkdir(parents=True)
    outside = tmp_path / "outside"
    link, fsync = os.link, os.fsync

    def move(folder: Path) -> None:
        folder.rename(outside)
        folder.symlink_to(outside, target_is_directory=True)

    def sync(fd: int) -> None:
        fsync(fd)
        if stage == "before-link" and stat.S_ISREG(os.fstat(fd).st_mode):
            move(vault.parent)

    def publish(src: str, dst: str, *, dst_dir_fd: int) -> None:
        assert stage != "before-link"
        if stage == "conflict" and dst.endswith(".md"):
            (inbox / dst).write_bytes(b"original")
        else:
            move(inbox)
        link(src, dst, dst_dir_fd=dst_dir_fd)
        if stage == "replaced":
            (outside / dst).unlink()
            (outside / dst).write_bytes(b"original")

    with patch("os.fsync", sync), patch("os.link", publish):
        assert_rejection(incoming(), vault, caplog, str(tmp_path))
    assert outside.exists()
    expected = [b"original"] if stage in ("conflict", "replaced") else []
    assert [p.read_bytes() for p in outside.rglob("*") if p.is_file()] == expected
