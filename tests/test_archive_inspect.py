import json
from pathlib import Path
from typing import Any

from second_brain.archive import main


def arguments(root: Path, *sources: str) -> list[str]:
    return [
        "inspect",
        *(
            item
            for key in (*sources, "report", "target", "backup")
            for item in ("--" + key, str(root / key))
        ),
    ]


def inspect(root: Path, *sources: str) -> dict[str, Any]:
    assert main(arguments(root, *sources)) == 0
    report: dict[str, Any] = json.loads((root / "report/report.json").read_text())
    return report


def test_empty_vault_produces_owner_only_report_without_copy(tmp_path: Path) -> None:
    (tmp_path / "vault").mkdir()
    report = inspect(tmp_path, "vault")
    assert report["totals"]["vault"] == {"ready": 0, "excluded": 0, "review": 0}
    assert report["plan"]["entries"] == []
    assert (tmp_path / "report").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / "report/report.json").stat().st_mode & 0o777 == 0o600
    assert set(tmp_path.iterdir()) == {tmp_path / "vault", tmp_path / "report"}


def test_invalid_roots_and_substitutions_do_not_write_or_disclose(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    active = tmp_path / "Стенд"
    active.mkdir()
    monkeypatch.setenv("TEST_VAULT_PATH", str(active))
    options = arguments(tmp_path, "vault")
    alias = tmp_path / "alias"
    alias.symlink_to(vault)
    for option, path in [
        ("vault", tmp_path / "нет"),
        ("vault", alias),
        ("target", alias / "dir"),
        ("backup", vault / "backup"),
        ("report", tmp_path / "target"),
        ("report", active / "logs"),
        ("report", Path.cwd()),
        ("report", vault / "out"),
    ]:
        args = options.copy()
        args[args.index("--" + option) + 1] = str(path)
        assert main(args) != 0
    assert main(arguments(tmp_path)) != 0
    assert not list(vault.iterdir()) and not list(active.iterdir())
    assert not (tmp_path / "report").exists()
    assert str(tmp_path) not in str(capsys.readouterr())


def test_vault_keeps_one_outcome_per_file_and_separates_indexing(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    identifier = "def77641-389d-4201-8c48-2b47d1e81286"
    files = {
        "Участок/Теплица.md": "# Теплица\nПроба",
        "Участок/.private": "",
        "Участок/схема.pdf": "test",
        "Черновики/Проба.md": "текст",
        "Шаблоны/Шаблон.md": "текст",
        ".hidden/Проба.md": "текст",
        "Работа.md": f"---\nid: {identifier}\n---\nИдея",
        "Ещё.md": f"---\nid: {identifier.upper()}\n---\nДругая",
        "Пусто.md": " ",
        "Ошибка.md": "---\na: [\n---\nТекст",
        "Нет.md": "---\nid:\n---\nТекст",
        "Спор.md": "а",
        "Спор.sync-conflict-20261230-120000-TEST.md": "б",
        "Z.md": "1",
        "z.md": "2",
        "Ё.md": "3",
        "Е\u0308.md": "4",
        "CON.md": "5",
        ".trash/1.md": "old",
        ".obsidian/1.md": "old",
        "09 Архив/Версии/2.md": "old",
        ".stversions/3.md": "old",
        "Работа.bak.md": "old",
    }
    for name, value in files.items():
        path = vault / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
    (vault / "Нечитаемый.md").write_bytes(b"\xff")
    (vault / "Ссылка.md").symlink_to(tmp_path)
    report = inspect(tmp_path, "vault")
    rows = {e["path"]: e for e in report["plan"]["entries"]}
    assert report["totals"]["vault"] == {"ready": 6, "excluded": 5, "review": 14}
    assert sorted(rows) == sorted([*files, "Нечитаемый.md", "Ссылка.md"])
    assert [r["path"] for r in rows.values() if r["index"]] == ["Участок/Теплица.md"]
    assert (
        rows["Участок/Теплица.md"]["private"]
        and rows["Участок/Теплица.md"]["action"] == "add_id"
    )
    assert rows["Участок/.private"]["action"] == "copy"
    for reason, names in {
        "duplicate_id": ["Работа.md", "Ещё.md"],
        "conflict": ["Спор.md", "Спор.sync-conflict-20261230-120000-TEST.md"],
        "collision": ["Z.md", "z.md", "Ё.md", "Е\u0308.md"],
        "invalid_name": ["CON.md"],
        "invalid_id": ["Нет.md"],
        "unavailable": ["Ссылка.md"],
        "empty": ["Пусто.md"],
        "invalid_yaml": ["Ошибка.md"],
        "encoding": ["Нечитаемый.md"],
    }.items():
        for name in names:
            assert rows[name]["reason"] == reason
            assert rows[name]["action"] == "skip"
    assert report["formats"]["vault"][".md"] == 23
    assert report["bytes"]["vault"] == sum(len(v.encode()) for v in files.values()) + 1
    assert "Участок" in report["plan"]["directories"]


def test_local_facts_estimates_and_versioned_plan(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    for folder in ("А", "Б"):
        (vault / folder).mkdir(parents=True)
        (vault / folder / "Датчик.md").write_text("# Теплица\nФасоль")
    note = vault / "Запись.md"
    note.write_text(
        "---\ntags: [проект]\ncategories: [Сад]\n---\n# Фасоль\n[[Датчик]] [[А/Датчик#Теплица|схема]] [[Нет]] #грядка"
    )
    report = inspect(tmp_path, "vault")
    assert report["tags"] == {"проект": 1, "грядка": 1}
    assert report["categories"] == {"Сад": 1}
    assert report["headings"]["Теплица"] == 2
    assert "фасоль" in report["suggestions"]["topics"]
    assert report["suggestions"]["duplicates"] == [["А/Датчик.md", "Б/Датчик.md"]]
    assert {link["address"]: link["status"] for link in report["links"]} == {
        "Датчик": "ambiguous",
        "А/Датчик#Теплица": "resolved",
        "Нет": "broken",
    }
    assert report["links"][1]["targets"] == ["А/Датчик.md"]
    space = report["space"]
    assert space["estimate"]["backup"] >= report["bytes"]["vault"]
    assert all(
        space["estimate"][key] > 0
        for key in ("database", "index", "working", "temporary")
    )
    assert set(space["free"]) == {"vault", "target", "backup", "report"}
    assert space["vps"] is None
    assert inspect(tmp_path, "vault")["fingerprint"] == report["fingerprint"]
    note.write_text("# Фасоль")
    updated = inspect(tmp_path, "vault")
    assert updated["fingerprint"] != report["fingerprint"]
    assert updated["changes"] == ["vault/Запись.md"]
    (vault / ".private").touch()
    private = inspect(tmp_path, "vault")
    assert private["fingerprint"] != updated["fingerprint"]
    assert "vault/А/Датчик.md" in private["changes"]


def test_only_saved_messages_are_counted_without_network_or_logging(
    tmp_path: Path, monkeypatch: Any, capsys: Any, caplog: Any
) -> None:
    import socket

    def forbidden(*args: object) -> None:
        raise AssertionError("Unexpected network request")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    export = tmp_path / "telegram"
    export.mkdir()
    (export / "фото.jpg").write_bytes(b"test")
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Без тегов.md").write_text("Ссылка https://example.invalid/")
    message = {
        "id": 892334,
        "type": "message",
        "text": "Закрытая https://example.invalid/",
        "date": "2026-12-30T12:00:00",
        "photo": "фото.jpg",
    }
    chat = {
        "type": "saved_messages",
        "id": 81812,
        "messages": [
            message,
            message | {"id": 892335, "photo": "нет.jpg"},
            {"type": "service", "id": 2},
            {"type": "message"},
        ],
    }
    foreign = {
        "type": "personal_chat",
        "name": "Избранное",
        "id": 123,
        "messages": [message | {"text": "Чужой", "file": "Чужой.png"}],
    }
    path = export / "result.json"
    path.write_text(json.dumps(chat))
    first = inspect(tmp_path, "telegram")
    assert first["totals"] == {"telegram": {"ready": 2, "excluded": 1, "review": 1}}
    assert first["attachments"] == {"available": 1, "warnings": 1}
    path.write_text(
        json.dumps(
            {
                "personal_information": {"user_id": 81812},
                "chats": {"list": [foreign, chat]},
            }
        )
    )
    before = {
        p: p.read_bytes() for p in (path, export / "фото.jpg", vault / "Без тегов.md")
    }
    both = inspect(tmp_path, "vault", "telegram")
    assert both["totals"]["telegram"] == first["totals"]["telegram"]
    assert both["totals"]["vault"]["ready"] == 1
    assert "Чужой" not in json.dumps(both, ensure_ascii=False)
    assert all(p.read_bytes() == v for p, v in before.items())
    path.write_text(json.dumps(foreign))
    assert main(arguments(tmp_path, "telegram")) != 0
    logs = str(capsys.readouterr()) + caplog.text
    for secret in (
        "Чужой",
        "892334",
        "Закрытая",
        "example.invalid",
        str(tmp_path),
        "фото.jpg",
    ):
        assert secret not in logs


def test_moved_report_directory_never_receives_results(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import os

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Данные.md").write_text("Закрытая заметка")
    report = tmp_path / "report"
    original = os.listdir
    moved = tmp_path / "Подмена"

    def replace(folder: int) -> list[str]:
        if report.exists() and not moved.exists() and os.path.samefile(folder, vault):
            report.rename(moved)
            report.mkdir(mode=0o700)
        return original(folder)

    monkeypatch.setattr(os, "listdir", replace)
    assert main(arguments(tmp_path, "vault")) != 0
    assert not list(moved.iterdir())


def test_moved_source_or_unsafe_marker_cannot_open_access(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import os

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Данные.md").write_text("---\n---\nЗакрытая заметка")
    (vault / ".private").symlink_to(tmp_path)
    rows = inspect(tmp_path, "vault")["plan"]["entries"]
    assert all(r["status"] == "review" for r in rows)
    (vault / ".private").unlink()
    row = inspect(tmp_path, "vault")["plan"]["entries"][0]
    assert row["action"] == "add_id"
    original = os.listdir
    moved = tmp_path / "Подмена"

    def replace(folder: int) -> list[str]:
        if not moved.exists() and os.path.samefile(folder, vault):
            vault.rename(moved)
            vault.mkdir()
            (vault / "Данные.md").write_text("Другая заметка")
        return original(folder)

    monkeypatch.setattr(os, "listdir", replace)
    assert main(arguments(tmp_path, "vault")) != 0


def test_safe_russian_summary_and_no_traceback_on_bad_data(
    tmp_path: Path, capsys: Any
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Маркер.md").write_text("---\nтекст: [Маркер\n---\n")
    inspect(tmp_path, "vault")
    out, err = capsys.readouterr()
    assert "требуют решения" in out and "Маркер" not in out + err
    (tmp_path / "report/report.json").write_text('{"Маркер":1}')
    assert main(arguments(tmp_path, "vault")) != 0
    assert "Маркер" not in str(capsys.readouterr())


def test_cross_source_collision_and_non_media_export_paths(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    folder = vault / "Избранное Telegram"
    folder.mkdir(parents=True)
    (folder / "1-2.md").write_text("Существующая заметка")
    export = tmp_path / "telegram"
    export.mkdir()
    (export / "Задача.md").write_text("---\ntype: task\n---\nДело")
    message = {
        "id": 1,
        "type": "message",
        "date": "2026-12-30T12:00:00",
        "file": "Задача.md",
    }
    (export / "result.json").write_text(
        json.dumps(
            {
                "type": "saved_messages",
                "id": 1,
                "messages": [message, message | {"id": 2, "file": "result.json"}],
            }
        )
    )
    report = inspect(tmp_path, "vault", "telegram")
    rows = report["plan"]["entries"]
    assert rows[0]["reason"] == rows[2]["reason"] == "collision"
    assert all("warning" in row["attachments"][0] for row in rows[1:])


def test_selected_export_changes_are_explained_and_space_includes_json(
    tmp_path: Path,
) -> None:
    export = tmp_path / "telegram"
    export.mkdir()
    path = export / "result.json"
    chat = {"name": "Избранное", "id": 1, "type": "saved_messages", "messages": []}
    path.write_text(json.dumps(chat))
    first = inspect(tmp_path, "telegram")
    assert first["space"]["estimate"]["backup"] >= first["bytes"]["telegram"] > 0
    path.write_text(json.dumps(chat | {"name": "Saved"}))
    after = inspect(tmp_path, "telegram")
    assert after["fingerprint"] != first["fingerprint"]
    assert "telegram/result.json" in after["changes"]


def test_inspection_compares_text_and_urls_across_sources_in_same_scope(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    url = "https://example.invalid/sensor"
    for i, folder in enumerate(("А", "Б", "В")):
        (vault / f"{folder}.md").write_text(
            f"---\nid: 019b34d1-38e2-7d61-b812-896fe59a1b0{i}\nurl: {url}\nprivate: {'true' if i == 2 else 'false'}\n---\nДатчик\n"
        )
    telegram = tmp_path / "telegram"
    telegram.mkdir()
    records = [
        {"id": n, "type": "message", "date": "2025-01-01", "text": message}
        for n, message in enumerate(("Датчик", [{"text": "Схема", "href": url}]), 1)
    ]
    (telegram / "result.json").write_text(
        json.dumps({"id": 12, "type": "saved_messages", "messages": records})
    )
    result = inspect(tmp_path, "vault", "telegram")["suggestions"]
    assert result["duplicates"] == [["А.md", "Б.md", "12-1"]]
    assert result["same_url"] == [["А.md", "Б.md", "12-2"]]
