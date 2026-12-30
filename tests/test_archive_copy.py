import json
from pathlib import Path
from typing import Any

from second_brain.archive import main


def run(root: Path, action: str, *args: str) -> int:
    return main(
        [
            action,
            *(
                item
                for key in ("vault", "telegram", "report", "target", "backup")
                if key not in {"vault", "telegram"} or (root / key).exists()
                for item in ("--" + key, str(root / key))
            ),
            *args,
        ]
    )


def report(root: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((root / "report/report.json").read_bytes())
    return data


def test_recover_only_selected_archive_including_private_files(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    folder = vault / "Сад"
    folder.mkdir(parents=True)
    (folder / ".private").touch()
    (folder / "Текст.md").write_bytes(b"sample")
    (folder / "Фото.bin").write_bytes(b"\x00\xff")
    export = tmp_path / "telegram"
    export.mkdir()
    branch = {
        "type": "saved_messages",
        "id": 11,
        "messages": [
            {"id": 9, "date": "2022-01-03", "type": "message", "file": "a.pdf"},
        ],
    }
    chats = [branch, {"type": "personal_chat", "messages": ["other-chat"]}]
    (export / "result.json").write_text(json.dumps({"chats": {"list": chats}}))
    (export / "a.pdf").write_bytes(b"selected")
    (export / "b.pdf").write_bytes(b"unselected")

    assert run(tmp_path, "inspect") == 0
    assert run(tmp_path, "backup") == 0
    data = report(tmp_path)
    assert data["backup"] == {"verified": 5, "restored": 5}
    backup = tmp_path / "backup" / data["fingerprint"]
    assert json.loads((backup / "telegram/result.json").read_bytes()) == branch
    assert (backup / "telegram/a.pdf").read_bytes() == b"selected"
    assert not (backup / "telegram/b.pdf").exists()
    for path in folder.iterdir():
        recovered = backup / "vault" / path.relative_to(vault)
        assert recovered.read_bytes() == path.read_bytes()
        assert not path.samefile(recovered)
    for path in backup.rglob("*"):
        assert not path.stat().st_mode & 0o077
    assert not (tmp_path / "target").exists()


def backed_up(root: Path) -> str:
    assert run(root, "inspect") == 0
    assert run(root, "backup") == 0
    return str(report(root)["fingerprint"])


def test_prepare_requires_verified_backup_exact_consent_and_space(
    tmp_path: Path, monkeypatch: Any
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "One.md").write_bytes(b"hello")
    assert run(tmp_path, "inspect") == 0
    fingerprint = report(tmp_path)["fingerprint"]
    prepare = ("prepare", "--approve", fingerprint)
    assert run(tmp_path, *prepare) != 0
    import os

    with monkeypatch.context() as m:
        stats = list(os.statvfs(tmp_path))
        stats[4] = 0
        m.setattr(os, "fstatvfs", lambda fd: os.statvfs_result(stats))
        assert run(tmp_path, "backup") != 0
        assert not (tmp_path / "backup").exists()
    assert run(tmp_path, "backup") == 0
    assert run(tmp_path, "prepare") != 0
    assert run(tmp_path, "prepare", "--approve", "another-plan") != 0
    path = tmp_path / "backup" / fingerprint / "vault/One.md"
    path.write_bytes(b"tampered")
    assert run(tmp_path, *prepare) != 0
    assert not (tmp_path / "target").exists()
    path.write_bytes(b"hello")
    assert run(tmp_path, *prepare) == 0
    assert (tmp_path / "target/One.md").read_bytes().endswith(b"\n---\nhello")


def test_preserve_bytes_except_missing_uuid_and_resolve_links(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    folder = vault / "Сад"
    folder.mkdir(parents=True)
    bom = b"\xef\xbb\xbf"
    original = {
        "Сад/.private": b"",
        "Сад/Фото.bin": b"\xff\x00",
        "Сад/One.md": bom
        + b"---\r\n# test\r\ntags: [ok]\r\nprivate: false\r\n---\r\n[[Three#A|B]]\r\n",
        "Two.md": bom + b"[[One]]\r\n![[Missing.pdf]]",
        "Three.md": b"---\nid: 019b34d1-38e2-7d61-b812-896fe59a1b02 # ok\n---\n# A",
    }
    for name, raw in original.items():
        (vault / name).write_bytes(raw)
    assert run(tmp_path, "prepare", "--approve", backed_up(tmp_path)) == 0
    identifiers = set()
    for name, raw in original.items():
        assert (vault / name).read_bytes() == raw
        result = (tmp_path / "target" / name).read_bytes()
        if name in {"Сад/One.md", "Two.md"}:
            from uuid import UUID

            identifier = UUID(result.split(b"id: ")[1].splitlines()[0].decode())
            identifiers.add(identifier)
            line = f"id: {identifier}\r\n".encode()
            if name == "Two.md":
                assert result == bom + b"---\r\n" + line + b"---\r\n" + raw[3:]
            else:
                assert result == raw[:8] + line + raw[8:]
        else:
            assert raw == result
    assert len(identifiers) == 2
    assert report(tmp_path)["working"]["links_changed"] == []


def test_stale_plan_duplicate_and_explicit_independent_copy(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    identifier = "019b34d1-38e2-7d61-b812-896fe59a1b02"
    raw = f'---\nid: "{identifier}" # original\n---\nBody'
    for name in ("X", "Y"):
        (vault / name).mkdir()
        (vault / name / "A.md").write_text(raw)
    (vault / "Bad.md").write_text("---\nid: ''\n---\nbody")
    (vault / "Repeated.md").write_text("---\nid: bad\nid: bad\n---\nbody")
    note = vault / "Link.md"
    note.write_text("[[A#Section|label]]")
    plan = backed_up(tmp_path)
    note.rename(vault / "Links.md")
    assert run(tmp_path, "prepare", "--approve", plan) != 0
    assert report(tmp_path)["changes"] == ["vault/Link.md", "vault/Links.md"]
    assert not (tmp_path / "target").exists()
    assert run(tmp_path, "prepare", "--approve", backed_up(tmp_path)) == 0
    target = tmp_path / "target"
    assert list(target.iterdir()) == [target / "Links.md"]
    assert report(tmp_path)["working"]["links_changed"][0]["now"] == []
    assert "[[A#Section|label]]" in (target / "Links.md").read_text()

    second = tmp_path / "second"
    second.mkdir()
    vault.rename(second / "vault")
    assert run(second, "inspect", "--independent", "Y/A.md") == 0
    data = report(second)
    assert data["links"][0]["status"] == "ambiguous"
    proposal = next(e for e in data["plan"]["entries"] if e["path"] == "Y/A.md")
    assert proposal["id"] != identifier
    assert run(second, "backup") == 0
    assert run(second, "prepare", "--approve", data["fingerprint"]) == 0
    target = second / "target"
    assert (target / "Y/A.md").read_text() == raw.replace(identifier, proposal["id"])
    assert "[[A#Section|label]]" in (target / "Links.md").read_text()
    assert not (target / "Bad.md").exists()


def test_resume_before_and_after_atomic_publication_and_reject_concurrent_run(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import os
    import subprocess
    import sys

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "One.md").write_bytes(b"untouched")
    plan = backed_up(tmp_path)
    target = tmp_path / "target/One.md"
    original_link = os.link
    staged = []

    def interrupted(source: str, dest: str, **kwargs: Any) -> None:
        if dest != "One.md" or not target.parent.exists():
            return original_link(source, dest, **kwargs)
        staged.append(Path(source).read_bytes())
        if len(staged) == 1:
            args = [sys.executable, "-m", "second_brain.archive", "resume"]
            for key in ("vault", "target", "backup", "report"):
                args.extend(["--" + key, str(tmp_path / key)])
            assert subprocess.run(args, check=False, timeout=15).returncode != 0
            raise OSError("disk full")
        original_link(source, dest, **kwargs)
        raise OSError("interrupted")

    with monkeypatch.context() as m:
        m.setattr(os, "link", interrupted)
        assert run(tmp_path, "prepare", "--approve", plan) != 0
        assert list(target.parent.iterdir()) == []
        assert run(tmp_path, "resume") != 0
        assert target.read_bytes() == staged[0] == staged[1]
    inode = target.stat().st_ino
    assert run(tmp_path, "resume") == 0
    assert run(tmp_path, "verify") == 0
    assert target.stat().st_ino == inode
    target.write_bytes(b"manual")
    assert run(tmp_path, "verify") != 0
    assert run(tmp_path, "resume") != 0
    assert target.read_bytes() == b"manual"
    target.unlink()
    assert run(tmp_path, "resume") != 0
    assert not target.exists()


def test_stop_and_private_marker_loss_block_remaining_publication(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import os

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / ".private").touch()
    (vault / "One.md").write_bytes(b"untouched")
    plan = backed_up(tmp_path)
    target = tmp_path / "target"
    original_link = os.link

    def stop_after_marker(source: str, dest: str, **kwargs: Any) -> None:
        original_link(source, dest, **kwargs)
        if dest == ".private":
            assert run(tmp_path, "stop") == 0

    with monkeypatch.context() as m:
        m.setattr(os, "link", stop_after_marker)
        assert run(tmp_path, "prepare", "--approve", plan) != 0
    assert list(target.iterdir()) == [target / ".private"]
    (target / ".private").unlink()
    assert run(tmp_path, "resume") != 0
    assert not list(target.iterdir())
    (target / ".private").touch()
    assert run(tmp_path, "resume") == 0
    assert (target / "One.md").read_bytes().endswith(b"untouched")
    target.rename(tmp_path / "moved")
    target.mkdir(mode=0o700)
    assert run(tmp_path, "verify") != 0
    assert run(tmp_path, "resume") != 0
    assert not list(target.iterdir())


def test_changed_privacy_in_source_during_publication(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import os

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "One.md").write_bytes(b"untouched")
    plan = backed_up(tmp_path)
    target = tmp_path / "target"
    original_link = os.link

    def change_access(source: str, dest: str, **kwargs: Any) -> None:
        if dest == "One.md":
            (vault / ".private").touch()
        original_link(source, dest, **kwargs)

    monkeypatch.setattr(os, "link", change_access)
    assert run(tmp_path, "prepare", "--approve", plan) != 0
    assert not list(target.iterdir())
    assert run(tmp_path, "resume") != 0
    assert "vault/.private" in report(tmp_path)["changes"]


def test_unsupported_header_is_isolated_before_other_notes_are_prepared(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Empty.md").write_bytes(b"---\n---\nbody")
    (vault / "Comment.md").write_bytes(b"---\n# keep this\n---\nbody")
    (vault / "Unsupported.md").write_bytes(b"---\n{tags: [x]}\n---\nbody")
    plan = backed_up(tmp_path)
    assert report(tmp_path)["totals"]["vault"]["ready"] == 2
    assert run(tmp_path, "prepare", "--approve", plan) == 0
    target = tmp_path / "target"
    assert (target / "Empty.md").read_bytes().startswith(b"---\nid: ")
    assert (target / "Comment.md").read_bytes().endswith(b"\n# keep this\n---\nbody")
    assert not (target / "Unsupported.md").exists()


def test_trial_restore_space_reserved_before_backup(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import os

    vault = tmp_path / "vault"
    vault.mkdir()
    for i in range(10):
        (vault / f"a{i}.bin").write_bytes(b"x" * 8192)
    stats = list(os.statvfs(tmp_path))
    stats[4] = 300_000 // stats[1]
    monkeypatch.setattr(os, "fstatvfs", lambda fd: os.statvfs_result(stats))
    assert run(tmp_path, "inspect") == 0
    assert run(tmp_path, "backup") != 0
    assert not (tmp_path / "backup").exists()


def test_moved_uuid_and_occupied_name_are_reported_without_replacement(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    raw = b"---\nid: 019b34d1-38e2-7d61-b812-896fe59a1b02\n---\nExample"
    (vault / "One.md").write_bytes(raw)
    assert run(tmp_path, "prepare", "--approve", backed_up(tmp_path)) == 0
    target = tmp_path / "target"
    original = target / "One.md"
    moved = target / "New.md"
    original.rename(moved)
    original.write_bytes(b"manual")
    assert run(tmp_path, "resume") != 0
    assert report(tmp_path)["working"]["conflicts"] == [
        {"path": "One.md", "occupied": True, "matches": ["New.md"]}
    ]
    assert original.read_bytes() == b"manual"
    assert moved.read_bytes() == raw


def test_stop_and_resume_never_replace_foreign_files(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "One.md").write_text("Пример")
    folder = tmp_path / "report"
    folder.mkdir(mode=0o700)
    path = folder / "stop.json"
    for registered in (False, True):
        if registered:
            assert run(tmp_path, "prepare", "--approve", backed_up(tmp_path)) == 0
        path.write_bytes(b"{}")
        for action in ("stop", "resume"):
            assert run(tmp_path, action) != 0
            assert path.read_bytes() == b"{}"
        path.unlink()


def test_unclaimed_report_path_remains_untouched_until_inspection(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    folder = tmp_path / "report"
    for action in ("stop", "resume"):
        assert run(tmp_path, action) != 0
        assert not folder.exists()
    folder.mkdir(mode=0o700)
    existing = folder / "report.json"
    existing.write_bytes(b"{}")
    assert run(tmp_path, "inspect") != 0
    assert existing.read_bytes() == b"{}"
