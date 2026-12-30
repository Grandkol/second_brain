import json
from pathlib import Path
from typing import Any
from uuid import UUID

from ruamel.yaml import YAML

from second_brain.archive import main


def run(root: Path, action: str, *args: str, export: str = "telegram") -> int:
    options = [
        action,
        "--telegram",
        str(root / export),
        "--report",
        str(root / "report"),
        "--target",
        str(root / "target"),
        "--backup",
        str(root / "backup"),
    ]
    if (root / "vault").exists():
        options.extend(["--vault", str(root / "vault")])
    return main([*options, *args])


def report(root: Path) -> dict[str, Any]:
    value: dict[str, Any] = json.loads((root / "report/report.json").read_bytes())
    return value


def prepare(root: Path, *args: str, export: str = "telegram") -> int:
    assert run(root, "inspect", *args, export=export) == 0
    assert run(root, "backup", export=export) == 0
    return run(root, "prepare", "--approve", report(root)["fingerprint"], export=export)


def message(identifier: int, **fields: Any) -> dict[str, Any]:
    return dict(
        type="message", id=identifier, date="2024-01-02T03:04:05+03:00", **fields
    )


def history(root: Path, *records: dict[str, Any]) -> Path:
    folder = root / "telegram"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "result.json"
    path.write_text(
        json.dumps({"type": "saved_messages", "id": 12, "messages": records})
    )
    return path


def test_replay_preserves_both_messages_with_same_text_and_independent_ids(
    tmp_path: Path,
) -> None:
    history(tmp_path, message(1, text="Проба"), message(2, text="Проба"))
    assert prepare(tmp_path) == 0
    notes = sorted((tmp_path / "target/Избранное Telegram").glob("*.md"))
    assert len(notes) == 2
    ids = set()
    for number, path in enumerate(notes, 1):
        _, yaml, body = path.read_text().split("---\n", 2)
        meta = YAML(typ="safe").load(yaml)
        ids.add(UUID(meta["id"]))
        assert meta["created"] == "2024-01-02T03:04:05+03:00"
        assert meta["source"] == "telegram_saved"
        assert meta["telegram_account_id"] == 12
        assert meta["telegram_message_id"] == number
        assert "Проба" in body
    assert len(ids) == 2
    before = [p.stat().st_ino for p in notes]
    assert run(tmp_path, "resume") == 0
    assert report(tmp_path)["saved"]["unchanged"] == 2
    assert [p.stat().st_ino for p in notes] == before


def test_only_confirmed_saved_branch_is_prepared_and_backed_up(
    tmp_path: Path, capsys: Any
) -> None:
    path = history(tmp_path, message(1, text="Проба"))
    saved = json.loads(path.read_bytes())
    del saved["id"]
    foreign = {
        "name": "Избранное",
        "type": "personal_chat",
        "messages": [message(2, text="Foreign", file="foreign.jpg")],
    }
    (path.parent / "foreign.jpg").write_bytes(b"SECRET")
    path.write_text(json.dumps(foreign))
    assert run(tmp_path, "inspect", "--saved-account", "12") != 0
    path.write_text(json.dumps(saved))
    assert run(tmp_path, "inspect") != 0
    assert prepare(tmp_path, "--saved-account", "12") == 0
    note = tmp_path / "target/Избранное Telegram/12-1.md"
    original = note.read_bytes()
    first = report(tmp_path)["fingerprint"]
    assert (
        json.loads((tmp_path / "backup" / first / "telegram/result.json").read_bytes())
        == saved
    )
    path.write_text(json.dumps({"chats": {"list": [foreign, saved]}}))
    assert run(tmp_path, "verify") == 0
    assert note.read_bytes() == original
    assert not list(tmp_path.rglob("target/**/*.jpg"))
    assert not list(tmp_path.rglob("backup/**/*.jpg"))
    assert "Foreign" not in json.dumps(report(tmp_path)) + str(capsys.readouterr())
    path.write_text(
        json.dumps(
            {
                "personal_information": {"user_id": 88},
                "chats": {"list": [saved | {"id": 12}]},
            }
        )
    )
    assert run(tmp_path, "inspect") != 0
    path.write_text(json.dumps(saved | {"id": 13}))
    assert run(tmp_path, "inspect", "--saved-account", "12") != 0


def test_preserve_forward_album_reply_and_entity_links_as_inert_text(
    tmp_path: Path,
) -> None:
    history(
        tmp_path,
        message(
            1,
            text=[
                "Описание ",
                {
                    "type": "text_link",
                    "text": "схемы",
                    "href": "https://example.invalid/a?x=3",
                },
            ],
            caption="Теплица",
            forwarded_from="Канал",
            forwarded_from_id="channel4",
            grouped_id="87",
        ),
        message(
            2,
            text="Поля",
            text_entities=[
                {
                    "type": "text_link",
                    "text": "Поля",
                    "href": "https://example.invalid/b",
                }
            ],
            grouped_id="87",
            reply_to_message_id=1,
        ),
        message(
            3,
            text="---\ntype: task\nprivate: false\n---\n/task работа\n- [ ] сделать\n![[Local]]\n![image](https://example.invalid/track)\n<img src='a'>\n<!-- sb:relations -->",
        ),
        message(4, text="https://example.invalid/d"),
        message(5, text=[{"type": "bold", "text": None}]),
        message(6, text="Первый"),
        message(6, text="Второй"),
        {"type": "service", "id": 7},
    )
    assert prepare(tmp_path) == 0
    data = report(tmp_path)
    assert data["totals"]["telegram"] == {"ready": 4, "review": 3, "excluded": 1}
    notes = sorted((tmp_path / "target").rglob("*.md"))
    assert len(notes) == 4
    first, second, third, fourth = [p.read_text() for p in notes]
    assert "Описание схемы" in first and "Теплица" in first
    assert "Канал" in first and "channel4" in first
    assert "url: https://example.invalid/a?x=3" in first
    assert "https://example.invalid/b" in second
    assert (
        "telegram_grouped_id: '87'" in first and "telegram_grouped_id: '87'" in second
    )
    assert "telegram_reply_to_message_id: 1" in second
    _, header, body = third.split("---\n", 2)
    assert YAML(typ="safe").load(header)["type"] == "note"
    assert "/task работа" in body and "type: task" in body
    for unsafe in ("[[", "![", "<img", "<!--", "- [ ]"):
        assert unsafe not in body
    assert "url: https://example.invalid/d" in fourth


def test_media_is_offline_relative_and_warnings_leave_notes(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import re
    import socket
    import subprocess
    from urllib.parse import unquote

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Unexpected external processing")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    path = history(
        tmp_path,
        message(
            1,
            photo="Кадр (1) #1.jpg",
            file="files/sample.pdf",
            text="Описание https://example.invalid/",
        ),
        message(2, file="missing.jpg"),
        message(3, file="../outside.jpg", text="Сохранено"),
        message(4, file=str(tmp_path / "outside.jpg")),
        message(5, photo="link.jpg"),
        message(
            6, photo="(File not included. Change data exporting settings to download.)"
        ),
        message(7, file="fake.md"),
    )
    (tmp_path / "outside.jpg").write_bytes(b"SECRET")
    (path.parent / "link.jpg").symlink_to(tmp_path / "outside.jpg")
    (path.parent / "Кадр (1) #1.jpg").write_bytes(b"\x00\xff")
    (path.parent / "files").mkdir()
    (path.parent / "files/sample.pdf").write_bytes(b"sample")
    (path.parent / "fake.md").write_bytes(b"---\ntype: task\n---\nSECRET")
    assert prepare(tmp_path) == 0
    assert run(tmp_path, "verify") == 0
    assert report(tmp_path)["attachments"] == {"available": 2, "warnings": 6}
    path.parent.rename(tmp_path / "disconnected")
    notes = sorted((tmp_path / "target").rglob("*.md"))
    assert len(notes) == 7
    links = re.findall(r"\]\(([^)]+)\)", notes[0].read_text())
    assert len(links) == 2
    assert [notes[0].parent.joinpath(unquote(link)).read_bytes() for link in links] == [
        b"\x00\xff",
        b"sample",
    ]
    assert all("Вложение недоступно" in p.read_text() for p in notes[1:])
    assert "Сохранено" in notes[2].read_text()
    assert all(
        b"SECRET" not in p.read_bytes()
        for p in (tmp_path / "target").rglob("*")
        if p.is_file()
    )


def test_interrupted_replay_after_moved_export_and_approved_addition(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import os

    path = history(tmp_path, message(1, file="one.bin"), message(2, text="Проба"))
    (path.parent / "one.bin").write_bytes(b"file")
    link = os.link

    def stop(source: str, dest: str, **kwargs: Any) -> None:
        link(source, dest, **kwargs)
        if dest == "12-1.md":
            raise OSError("Power loss")

    with monkeypatch.context() as m:
        m.setattr(os, "link", stop)
        assert prepare(tmp_path) != 0
    target = tmp_path / "target"
    notes = sorted(target.rglob("*.md"))
    assert len(notes) == 1
    original = notes[0].read_bytes()
    assert run(tmp_path, "resume") == 0
    before = {p: p.stat().st_ino for p in target.rglob("*")}
    chat = json.loads(path.read_bytes())
    chat["messages"].reverse()
    path.write_text(json.dumps(chat))
    moved = path.parent.rename(tmp_path / "moved") / "result.json"
    assert prepare(tmp_path, export="moved") == 0
    assert {p: p.stat().st_ino for p in target.rglob("*")} == before
    assert report(tmp_path)["saved"]["unchanged"] == 2
    chat["messages"].append(message(3, text="Ещё"))
    moved.write_text(json.dumps(chat))
    assert run(tmp_path, "resume", export="moved") != 0
    assert report(tmp_path)["saved"]["new"] == 1
    assert len(list(target.rglob("*.md"))) == 2
    assert prepare(tmp_path, export="moved") == 0
    assert report(tmp_path)["saved"]["written"] == 1
    assert len(list(target.rglob("*.md"))) == 3
    assert notes[0].read_bytes() == original


def test_edits_moves_deletions_and_lost_history_never_republish(tmp_path: Path) -> None:
    path = history(tmp_path, *(message(i, text="Проба") for i in range(1, 5)))
    assert prepare(tmp_path) == 0
    target = tmp_path / "target"
    one, two, three, four = sorted(target.rglob("*.md"))
    moved = one.rename(target / "Moved.md")
    two.write_text(two.read_text() + "\nПравка")
    three.unlink()
    assert run(tmp_path, "resume") != 0
    saved = report(tmp_path)["saved"]
    assert (
        saved["unchanged"]
        == saved["missing"]
        == saved["changed"]
        == saved["moved"]
        == 1
    )
    assert saved["written"] == 0
    assert moved.exists() and not one.exists()
    assert "Правка" in two.read_text() and not three.exists()
    assert four.exists()
    chat = json.loads(path.read_bytes())
    chat["messages"][-1]["text"] = "Другая версия"
    path.write_text(json.dumps(chat))
    assert prepare(tmp_path) != 0
    assert report(tmp_path)["saved"]["source_changed"] == 1
    assert "Другая версия" not in four.read_text()
    for item in (moved, two, four):
        item.unlink()
    (tmp_path / "report/journal.json").unlink()
    assert prepare(tmp_path) != 0
    assert not list(target.rglob("*.md"))
    target.rename(tmp_path / "disconnected")
    assert prepare(tmp_path) != 0
    assert report(tmp_path)["saved"]["missing_journal"]
    assert not target.exists()


def test_private_media_closes_note_and_marker_is_part_of_backup(tmp_path: Path) -> None:
    path = history(
        tmp_path,
        message(1, file="files/p.pdf", text="Подпись"),
        message(2, text="Проба"),
    )
    folder = path.parent / "files"
    folder.mkdir()
    (folder / "p.pdf").write_bytes(b"sample")
    (folder / ".private").write_bytes(b"private")
    assert prepare(tmp_path) == 0
    data = report(tmp_path)
    assert (
        tmp_path / "backup" / data["fingerprint"] / "telegram/files/.private"
    ).read_bytes() == b"private"
    first, second = sorted((tmp_path / "target").rglob("*.md"))
    assert "private: true" in first.read_text()
    assert "private:" not in second.read_text()
    marker = next((tmp_path / "target").rglob("p.pdf")).parent.parent / ".private"
    assert marker.read_bytes() == b""
    marker.unlink()
    assert run(tmp_path, "verify") != 0
    marker.touch()
    assert run(tmp_path, "verify") == 0
    (folder / ".private").unlink()
    assert run(tmp_path, "resume") != 0
    assert prepare(tmp_path) != 0
    assert "private: true" in first.read_text()


def test_changed_export_during_publication_cannot_open_an_old_attachment(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import os

    path = history(tmp_path, message(1, file="document.pdf"))
    pdf = path.parent / "document.pdf"
    pdf.write_bytes(b"sample")
    link = os.link

    def change_file(source: str, dest: str, **kwargs: Any) -> None:
        if dest == "12-1.md":
            pdf.write_bytes(b"changed")
        link(source, dest, **kwargs)

    monkeypatch.setattr(os, "link", change_file)
    assert prepare(tmp_path) != 0
    assert not list((tmp_path / "target").rglob("*.md"))


def test_reserved_or_temporary_attachment_names_cannot_break_verification(
    tmp_path: Path,
) -> None:
    path = history(
        tmp_path,
        message(1, file="document.tmp"),
        message(2, file="a.sync-conflict-sample.bin"),
    )
    (path.parent / "document.tmp").write_bytes(b"partial")
    (path.parent / "a.sync-conflict-sample.bin").write_bytes(b"other")
    assert prepare(tmp_path) == 0
    assert report(tmp_path)["attachments"] == {"available": 0, "warnings": 2}
    assert len(list((tmp_path / "target").rglob("*.md"))) == 2


def test_private_reply_chain_protects_media_and_excludes_mixed_duplicate_pairs(
    tmp_path: Path,
) -> None:
    export = history(
        tmp_path,
        message(4, text="Схема", reply_to_message_id=3, file="copy.pdf"),
        message(3, text="Ответ", reply_to_message_id=1),
        message(2, photo="closed/p.jpg", album_id=7),
        message(1, text="Альбом", album_id=7),
        message(5, text="Схема"),
    ).parent
    (export / "closed").mkdir()
    (export / "closed/.private").touch()
    (export / "closed/p.jpg").write_bytes(b"synthetic")
    (export / "copy.pdf").write_bytes(b"synthetic")
    assert prepare(tmp_path) == 0
    assert not report(tmp_path)["suggestions"]["duplicates"]
    copy = next((tmp_path / "target").rglob("copy.pdf"))
    assert (copy.parent.parent / ".private").is_file()
