from pathlib import Path
from shutil import copyfile
from unittest.mock import patch

import pytest
from aiogram.methods import SendMessage
from aiogram.types import ForceReply, InlineKeyboardMarkup, LinkPreviewOptions, Message

from tests.integration.scenario import Scenario
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database")


def test_read_current_private_note_after_move_and_restart(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    body = "На съёмку взять второй аккумулятор и карту памяти"
    receipt = app.message(body)
    assert receipt.text == "🔒 ✅ Заметка сохранена"
    (path,) = tmp_path.rglob("*.md")
    history = tmp_path / ".stversions"
    history.mkdir()
    copyfile(path, history / path.name)
    path = path.rename(tmp_path / "секретный-файл.md")
    current = "<b>Съёмка</b> & *пример*\n\nhttps://example.invalid/marker"
    path.write_text(path.read_text().replace(body, current))
    app.restart()
    repeat = app.message(body)
    app.message("/save_private", 3)
    for result in (receipt, repeat):
        before = len(app.messages)
        app.click(result, "Открыть заметку", sender=OWNER + 1)
        app.click(result, "Открыть заметку", group=True)
        assert len(app.messages) == before
        app.click(result, "Открыть заметку")
        page = app.messages[-1]
        assert "📝" in page.text and "🔒" in page.text and current in page.text
        assert page.parse_mode is None
        assert isinstance(page.link_preview_options, LinkPreviewOptions)
        assert page.link_preview_options.is_disabled
        assert path.name not in page.text
        assert isinstance(page.reply_markup, InlineKeyboardMarkup)
        assert path.name not in str(page.reply_markup) and "marker" not in str(
            page.reply_markup
        )
        app.click(page, "Сведения о файле")
        details = app.messages[-1]
        assert path.name in details.text and str(tmp_path) not in details.text
        app.click(details, "Назад")
        assert app.messages[-1].text == page.text
        app.click(page, "Назад")
        assert app.messages[-1].text == receipt.text
    assert path.name not in caplog.text and "marker" not in caplog.text
    app.message("/note Ещё одна", 4)
    (other,) = (tmp_path / "Inbox").glob("*.md")
    assert "private: true" in other.read_text()


def test_long_note_is_read_in_both_directions_without_truncation(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    receipt = app.message("/note Начало")
    (path,) = tmp_path.rglob("*.md")
    body = "Начало\n\n" + "📷" * 4100 + "\n\nКонец"
    path.write_text(path.read_text().replace("Начало", body))
    app.click(receipt, "Открыть заметку")
    first = app.messages[-1]
    chunks = []
    while True:
        page = app.messages[-1]
        assert len(page.text.encode("utf-16-le")) <= 8192
        chunks.append(page.text.split("\n\n", 1)[1])
        if "Конец" in page.text:
            break
        assert len(chunks) < 10
        app.click(page, "Далее")
    assert "".join(chunks) == body
    for _ in chunks[1:]:
        app.click(app.messages[-1], "Предыдущая")
    assert app.messages[-1].text == first.text


def ask(app: Scenario, receipt: SendMessage) -> Message:
    app.click(receipt, "Открыть заметку")
    app.click(app.messages[-1], "Исправить текст")
    question = app.messages[-1]
    assert isinstance(question.reply_markup, ForceReply)
    prompt = incoming(
        message_id=100 + len(app.messages),
        text=question.text,
        **{"from": {"id": app.bot.id, "is_bot": True, "first_name": "Demo"}},
    ).message
    assert prompt
    return prompt


def reply(
    app: Scenario, prompt: Message, text: str, message_id: int = 20
) -> SendMessage:
    app.feed(incoming(text=text, message_id=message_id, reply_to_message=prompt))
    return app.messages[-1]


def test_preview_then_save_only_note_text_on_two_copies(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    app.message("/private_on", 1)
    old = "Аккумулятор\n\nКарта памяти"
    receipt = app.message("/note " + old)
    (path,) = vault.rglob("*.md")
    custom = path.read_text().replace(
        "private: true", "private: true  # keep\ntags: [тест]"
    )
    custom += "\n\n![[Голос/test.ogg]]\n\n## Связи\n\n- [[План]]"
    path.write_bytes(custom.replace("\n", "\r\n").encode("utf-8-sig"))
    peer = tmp_path / "desktop"
    peer.mkdir()
    desktop = copyfile(path, peer / path.name)
    before = desktop.read_bytes()
    prompt = ask(app, receipt)
    app.restart()
    new = "Аккумулятор\n\nКарта памяти и штатив <3"
    preview = reply(app, prompt, new)
    assert old in preview.text and new in preview.text and "🔒" in preview.text
    assert new not in str(preview.reply_markup)
    app.feed(incoming("edited_message", message_id=2, text="Другая запись"))
    app.click(preview, "Сохранить правку", sender=OWNER + 1)
    app.click(preview, "Сохранить правку", group=True)
    assert path.read_bytes() == before
    app.restart()
    app.click(preview, "Сохранить правку")
    assert "Правка сохранена" in app.messages[-1].text
    app.click(preview, "Сохранить правку")
    app.click(receipt, "Открыть заметку")
    assert new in app.messages[-1].text
    assert list(vault.rglob("*.md")) == [path]
    assert desktop.read_bytes() == before
    copyfile(path, desktop)
    assert desktop.read_bytes() == before.replace(
        "Карта памяти".encode(), "Карта памяти и штатив <3".encode()
    )


def test_obsidian_edit_requires_fresh_preview_of_both_versions(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    receipt = app.message("/note Старое")
    (path,) = vault.rglob("*.md")
    desktop = copyfile(path, tmp_path / "windows.md")
    preview = reply(app, ask(app, receipt), "Штатив")
    desktop.write_text(desktop.read_text().replace("Старое", "Камера"))
    copyfile(desktop, path)
    app.click(preview, "Сохранить правку")
    conflict = app.messages[-1]
    assert "Камера" in conflict.text and "Штатив" in conflict.text
    app.restart()
    app.click(preview, "Сохранить правку")
    assert path.read_bytes() == desktop.read_bytes()
    app.click(conflict, "Сохранить правку")
    assert path.read_bytes() == desktop.read_bytes().replace(
        "Камера".encode(), "Штатив".encode()
    )


def test_cancel_invalidates_buttons_and_replies_without_recapturing(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    receipt = app.message("/note Исходный текст")
    (path,) = tmp_path.rglob("*.md")
    original = path.read_bytes()
    first = ask(app, receipt)
    question = ask(app, receipt)
    url = "https://example.invalid/marker"
    for mistake in (
        first,
        question.model_copy(update={"message_id": 999}),
        question.model_copy(update={"from_user": None}),
    ):
        assert "устарела" in reply(app, mistake, url, 30 + len(app.messages)).text
    assert "непуст" in reply(app, question, " \n\t", 40).text
    preview = reply(app, question, url, 41)
    assert url in preview.text
    app.click(preview, "Отмена")
    assert "отменена" in app.messages[-1].text
    app.restart()
    app.click(preview, "Сохранить правку")
    assert "устарела" in reply(app, question, url, 42).text
    assert list(tmp_path.rglob("*.md")) == [path] and path.read_bytes() == original
    app.message("Обычная мысль", 50)
    assert path.read_bytes() == original and len(list(tmp_path.rglob("*.md"))) == 2


def test_unsupported_content_and_oversize_edits_require_obsidian(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    for i, link in enumerate(
        ("![[audio.ogg]]", "![](photo.jpg)", "[[План]]", "[место](map.md)")
    ):
        receipt = app.message("/note Материал " + link + " в тексте", i + 1)
        app.click(receipt, "Открыть заметку")
        app.click(app.messages[-1], "Исправить текст")
        assert "Obsidian" in app.messages[-1].text
    receipt = app.message("/note Проверка", 10)
    originals = {p: p.read_bytes() for p in tmp_path.rglob("*.md")}
    prompt = ask(app, receipt)
    result = reply(app, prompt, "📷" * 2100)
    assert "Obsidian" in result.text and result.reply_markup is None
    assert {p: p.read_bytes() for p in tmp_path.rglob("*.md")} == originals


def test_edit_stops_on_conflict_duplicate_or_missing_live_note(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    receipt = app.message("/note Исходный текст")
    (path,) = tmp_path.rglob("*.md")
    preview = reply(app, ask(app, receipt), "Правка")
    before = path.read_bytes()
    copy = copyfile(path, tmp_path / "copy.md")
    history = tmp_path / ".stversions"
    history.mkdir()
    archived = copyfile(path, history / path.name)
    conflict = tmp_path / "test.sync-conflict-20261006-090000-DEVICE.md"
    for state in ("duplicate", "conflict", "deleted"):
        if state == "conflict":
            copy.unlink()
            path.rename(conflict)
        if state == "deleted":
            conflict.unlink()
        for source, label in (
            (receipt, "Открыть заметку"),
            (preview, "Сохранить правку"),
        ):
            app.click(source, label)
            assert (
                "Проверьте" in app.messages[-1].text
                and app.messages[-1].reply_markup is None
            )
            assert all(p.read_bytes() == before for p in tmp_path.rglob("*.md"))
    assert list(tmp_path.rglob("*.md")) == [archived]


def test_disk_failure_and_read_only_file_keep_original(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    app = Scenario(tmp_path)
    receipt = app.message("/note Исходный текст")
    (path,) = tmp_path.rglob("*.md")
    preview = reply(app, ask(app, receipt), "Правка")
    before = path.read_bytes()
    with patch("os.fsync", side_effect=OSError("disk-marker")):
        app.click(preview, "Сохранить правку")
    assert "Проверьте" in app.messages[-1].text and path.read_bytes() == before
    assert "disk-marker" not in caplog.text
    path.chmod(0o400)
    app.click(preview, "Сохранить правку")
    assert "Проверьте" in app.messages[-1].text and path.read_bytes() == before


def test_trash_and_article_cannot_be_edited_as_the_captured_note(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    receipt = app.message("/note Исходный текст")
    (path,) = tmp_path.rglob("*.md")
    preview = reply(app, ask(app, receipt), "Правка")
    trash = tmp_path / ".trash"
    trash.mkdir()
    discarded = path.rename(trash / path.name)
    before = discarded.read_bytes()
    app.click(receipt, "Открыть заметку")
    assert app.messages[-1].reply_markup is None
    app.click(preview, "Сохранить правку")
    assert discarded.read_bytes() == before
    discarded.rename(path)
    for kind in ("task", "article", "bookmark"):
        path.write_bytes(before.replace(b"id: ", f"type: {kind}\nid: ".encode()))
        app.click(receipt, "Открыть заметку")
        assert app.messages[-1].reply_markup is None
        app.click(preview, "Сохранить правку")
        assert app.messages[-1].reply_markup is None


def test_private_edit_never_enters_an_open_note(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    receipt = app.message("/note Материал")
    (path,) = tmp_path.rglob("*.md")
    before = path.read_bytes()
    for i, command in enumerate(("/save_private", "/private_on", "/private_off")):
        app.message(command, 10 * i + 3)
        question = ask(app, receipt)
        result = reply(app, question, "Закрытый текст", 10 * i + (2 if i == 2 else 4))
        assert "🔒" in result.text and "открыт" in result.text
        assert result.reply_markup is None
        assert path.read_bytes() == before
        if not i:
            assert "🔒" not in app.message("/note Следующий", 5).text


def test_private_preview_stays_closed_after_policy_changes(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    receipt = app.message("/note Материал")
    (path,) = tmp_path.rglob("*.md")
    original = path.read_bytes()
    marker = path.parent / ".private"
    marker.touch()
    preview = reply(app, ask(app, receipt), "Закрытый текст")
    marker.unlink()
    app.restart()
    app.click(preview, "Сохранить правку")
    assert app.messages[-1].reply_markup is None
    assert "🔒" in app.messages[-1].text
    marker.touch()
    app.click(preview, "Сохранить правку")
    marker.unlink()
    assert path.read_bytes() == original
    preview = reply(app, ask(app, receipt), "Новый текст", 21)
    app.message("/private_on", 22)
    app.click(preview, "Сохранить правку")
    assert "🔒" in app.messages[-1].text
    assert path.read_bytes() == original


def test_private_question_cannot_accept_reply_after_folder_opens(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    receipt = app.message("/note Материал")
    (path,) = tmp_path.rglob("*.md")
    marker = path.parent / ".private"
    marker.touch()
    prompt = ask(app, receipt)
    marker.unlink()
    app.restart()
    result = reply(app, prompt, "Приватный ответ")
    assert result.reply_markup is None and "🔒" in result.text
    assert "Приватный ответ" not in path.read_text()
