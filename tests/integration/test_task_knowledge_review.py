from pathlib import Path

import pytest

from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_knowledge import answer, choose, enable, settings
from tests.integration.test_task_search import record

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def test_review_applies_only_the_selected_unchanged_snapshot(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    enable(app)
    paths = [
        record(tmp_path / f"Опыт {i}.md", "Возможно, AI-агенты?") for i in range(1, 8)
    ]
    app.restart()
    group = app.message("/review")
    assert "Искусственный интеллект/AI-агенты" in group.text
    assert "Неясный контекст" in group.text and "Выбрано 7 из 7" in group.text
    assert all(path.stem in group.text for path in paths)
    preview = choose(app, "Исключить 1")
    assert "Выбрано 6 из 7" in preview.text
    paths[1].write_text(paths[1].read_text() + "\nМоя правка")
    late = record(tmp_path / "Опыт 8.md", "Возможно, AI-агенты?")
    app.restart()
    before = [p.read_bytes() for p in paths + [late]]
    result = choose(app, "Принять", preview)
    assert "Изменено 5" in result.text and "Исключено 1" in result.text
    assert "Спорных 1" in result.text and "верси" in result.text
    for i, path in enumerate(paths + [late]):
        if 2 <= i <= 6:
            assert path.read_text().count("Искусственный интеллект/AI-агенты") == 1
        else:
            assert path.read_bytes() == before[i]
    after = [p.read_bytes() for p in paths + [late]]
    choose(app, "Принять", preview)
    assert [p.read_bytes() for p in paths + [late]] == after
    paths[2].write_text(
        paths[2].read_text().replace("categories:", "tags: [Ручной]\ncategories:")
        + "\nПродолжение"
    )
    paths[3].write_text(
        paths[3].read_text().replace("Искусственный интеллект/AI-агенты", "Замена")
    )
    app.restart()
    undo = choose(app, "Отменить разметку", result)
    assert "Отменено 4" in undo.text
    assert "Ручной" in paths[2].read_text() and paths[2].read_text().endswith(
        "Продолжение"
    )
    assert "Замена" in paths[3].read_text()
    assert all("Искусственный интеллект/AI-агенты" not in p.read_text() for p in paths)


def test_retry_reconciles_publish_and_skips_successes(tmp_path: Path) -> None:
    import os
    import stat
    from unittest.mock import patch

    app = Scenario(tmp_path)
    enable(app)
    paths = [record(tmp_path / f"{i}.md", "#Опыт") for i in range(3)]
    app.restart()
    group = app.message("/review")
    sync = os.fsync
    writes = 0

    def interrupt(fd: int) -> None:
        nonlocal writes
        if stat.S_ISREG(os.fstat(fd).st_mode):
            writes += 1
            if writes == 1:
                raise OSError
        elif writes == 2:
            raise OSError
        sync(fd)

    with patch("os.fsync", interrupt):
        partial = choose(app, "Принять", group)
    assert "Изменено 2" in partial.text and "Ошибок 1" in partial.text
    assert "tags:" not in paths[0].read_text()
    published = [p.read_bytes() for p in paths[1:]]
    app.restart()
    late = record(tmp_path / "later.md", "#Опыт")
    app.restart()
    result = choose(app, "Повторить", partial)
    assert "Изменено 3" in result.text and "Ошибок 0" in result.text
    assert "tags:" not in late.read_text()
    assert [p.read_bytes() for p in paths[1:]] == published
    assert all(p.read_text().count("Опыт") == 2 for p in paths)
    assert "Отменено 3" in choose(app, "Отменить разметку", result).text


def test_review_corrects_suggestion_and_can_approve_dictionary_separately(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock, patch

    from aiogram.types import User

    app = Scenario(tmp_path)
    enable(app)
    path = record(tmp_path / "Field.md", "Система #Рысь")
    before = path.read_bytes()
    app.restart()
    group = app.message("/review")
    me = User(id=app.bot.id, is_bot=True, first_name="Demo")
    with patch.object(app.bot, "me", AsyncMock(return_value=me)):
        menu = app.message("/menu", 3)
    assert choose(app, "Предложения", menu).text == group.text
    assert "Рысь" in group.text and "Новый тег" in group.text
    choose(app, "Изменить")
    revised = answer(app, "#Барс")
    assert "Барс" in revised.text and "Выбрано 1 из 1" in revised.text
    accepted = choose(app, "Добавить в словарь", revised)
    assert "словар" in accepted.text and "Барс" in settings(app).text
    assert path.read_bytes() == before
    assert "Изменено 1" in choose(app, "Принять", accepted).text
    assert app.read()["tags"] == ["Барс"]
    assert "Рысь" not in settings(app).text
    later = record(tmp_path / "Other.md", "Барс")
    app.restart()
    assert 'tags: ["Барс"]' in later.read_text()
    assert "Предложений пока нет" in app.message("/review", 4).text


def test_rejection_survives_rename_and_formatting_without_lifting_manual_ban(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    enable(app)
    path = record(tmp_path / "Field.md", "Введение\n\n## Python и #Рысь")
    app.restart()
    assert app.read()["tags"] == ["Python"]
    path.write_text(path.read_text().replace('tags: ["Python"]', "tags: []"))
    before = path.read_bytes()
    app.restart()
    group = app.message("/review")
    assert "Рысь" in group.text
    choose(app, "Отклонить")
    assert path.read_bytes() == before
    assert "устарело" in choose(app, "Принять", group).text
    folder = tmp_path / "Другие"
    folder.mkdir()
    path = path.rename(folder / "Набросок.md")
    path.write_text(path.read_text().replace("## Python и", "### **Python**  и"))
    app.restart()
    assert "Предложений пока нет" in app.message("/review", 3).text
    path.write_text(path.read_text() + "\nНовый подход к Python.")
    app.restart()
    assert "Рысь" in app.message("/review", 4).text
    choose(app, "Принять")
    assert app.read()["tags"] == ["Рысь"]
    assert "Рысь" not in settings(app).text


def test_review_separates_privacy_and_rechecks_message_scope_and_access(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.test_capture import OWNER

    app = Scenario(tmp_path)
    enable(app)
    ordinary = record(tmp_path / "Field.md", "#Рысь")
    closed = record(tmp_path / "СкрытыйМаркер.md", "#Рысь", "private: true\n")
    secret = record(tmp_path / "Other.md", "#ТайныйМаркер", "private: true\n")
    app.restart()
    group = app.message("/review")
    assert "Выбрано 1 из 1" in group.text and "Field" in group.text
    assert "Маркер" not in visible(group) and "🔒" not in group.text
    app.click(group, "Принять", sender=OWNER + 1)
    app.click(group, "Принять", group=True)
    assert app.messages[-1] == group
    fake = group.model_copy()
    app.ids[id(fake)] = app.ids[id(group)] + 1
    assert "устарело" in choose(app, "Принять", fake).text
    locked = choose(app, "Далее", group)
    assert "🔒" in locked.text and "СкрытыйМаркер" in locked.text
    assert "Field" not in visible(locked) and "словарь" not in visible(locked)
    assert "ТайныйМаркер" in choose(app, "Далее", locked).text
    current = app.message("/review", 3)
    ordinary.write_text(ordinary.read_text().replace("id:", "private: true\nid:"))
    for label in ("Изменить", "Принять"):
        response = choose(app, label, current)
        assert "Field" not in visible(response) and "Рысь" not in visible(response)
    assert all("tags:" not in p.read_text() for p in (ordinary, closed, secret))
    assert "Маркер" not in caplog.text


def test_review_requires_viewing_every_page_before_deciding(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    enable(app)
    paths = [record(tmp_path / f"Page{i}.md", "#Рысь") for i in range(1, 10)]
    app.restart()
    group = app.message("/review")
    assert "Принять" not in visible(group) and "Page9" not in visible(group)
    first = choose(app, "Исключить 1")
    last = choose(app, "Ещё записи", first)
    assert "Page9" in last.text and "Выбрано 8 из 9" in last.text
    choose(app, "Отклонить", last)
    assert all("tags:" not in p.read_text() for p in paths)
    pending = app.message("/review", 3)
    assert "Выбрано 1 из 1" in pending.text and "Page1" in pending.text


def test_digest_counts_groups_once_and_reminders_ignore_stalled_classification(
    tmp_path: Path,
) -> None:
    import os
    import stat
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, get_ident
    from unittest.mock import patch

    app = Scenario(tmp_path)
    enable(app)
    record(tmp_path / "One.md", "#Маркер")
    record(tmp_path / "Two.md", "#Маркер")
    record(tmp_path / "Three.md", "#Секрет", "private: true\n")
    app.message("/task Завтра в 10:00 Съёмка", 3)
    app.restart()
    worker = Scenario(tmp_path)
    slow = record(tmp_path / "Slow.md", "Python")
    sync = os.fsync
    started, release = Event(), Event()

    def process() -> None:
        thread = get_ident()

        def stall(fd: int) -> None:
            if (
                get_ident() != thread
                and stat.S_ISREG(os.fstat(fd).st_mode)
                and not started.is_set()
            ):
                started.set()
                assert release.wait(10)
            sync(fd)

        with patch("os.fsync", stall):
            worker.restart()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(process)
        try:
            assert started.wait(10)
            assert "tags:" not in slow.read_text()
            sent = app.tick("2026-10-06T07:00Z", workers=2)
            assert len(sent) == 2
            (digest,) = [m for m in sent if m.text.startswith("Ближайшее дело")]
            assert digest.text.count("Предложения · 2") == 1
            assert "Секрет" not in visible(digest) and "Маркер" not in visible(digest)
            assert all("Съёмка" in m.text for m in sent)
        finally:
            release.set()
        future.result()
    assert "tags:" in slow.read_text()
    app.now = app.sent
    app.restart()
    assert not app.tick("2026-10-06T07:00Z")
    app.message("/settings 09:00 Asia/Tokyo", 4)
    (tomorrow,) = app.tick("2026-10-07T00:00Z")
    assert tomorrow.text.count("Предложения · 2") == 1
    for i in range(2):
        choose(app, "Отклонить", app.message("/review", 5 + i))
    (empty,) = app.tick("2026-10-08T00:00Z")
    assert "Предложения" not in empty.text


def test_review_groups_equivalent_tags_and_skips_manual_assignments(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    enable(app)
    paths = [
        record(tmp_path / f"Page{i}.md", tag)
        for i, tag in enumerate(("#Рысь", "#рысь", "#РЫСЬ"))
    ]
    app.restart()
    paths[1].write_text(paths[1].read_text().replace("id:", "tags: [Рысь]\nid:"))
    assert "Выбрано 2 из 2" in app.message("/review").text
    choose(app, "Отклонить")
    app.restart()
    assert "Предложений пока нет" in app.message("/review", 3).text
