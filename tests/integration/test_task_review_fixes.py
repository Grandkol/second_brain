from decimal import Decimal
from pathlib import Path

import pytest

from second_brain.ai import Model, Provider
from tests.integration.scenario import Scenario
from tests.integration.test_task_summaries import Analyst, analyze, article

pytestmark = pytest.mark.usefixtures("database", "offline_ai", "legacy_summaries")


def test_manual_quote_expires_before_worker(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    article(app)
    model = Analyst()
    app.provider = model.provider
    app.restart()
    app.click(app.messages[-1], "Конспект")
    assert "$0,02" in app.messages[-1].text
    app.click(app.messages[-1], "Создать конспект")
    app.provider = Provider((Model("sample", "Standard", Decimal(3)),), model.exchange)
    app.restart()
    assert analyze(app)
    assert not model.inputs
    assert "Настройки изменились" in app.messages[-1].text
    assert "Остаток $15,00" in app.message("/budget", 20).text


def test_preview_does_not_deadlock_access_check(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor, wait
    from uuid import uuid4

    from second_brain.privacy import privacy_mode
    from second_brain.task_versions import Connection
    from tests.integration.test_task_ai import account
    from tests.test_capture import OWNER

    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    app.click(app.message("/ai", 1), "Включить предпросмотр")
    article(app)
    assert analyze(app)
    preview = app.messages[-1]

    with ThreadPoolExecutor() as pool:

        def allowed(db: Connection) -> bool:
            if len(model.inputs) == 1 and not readers:
                readers.append(pool.submit(app.click, preview, "Читать конспект"))
                wait(readers, timeout=0.3)
            db.execute("SET LOCAL lock_timeout='1s'")
            return not privacy_mode(db, app.bot.id, OWNER)[0]

        from concurrent.futures import Future

        readers: list[Future[None]] = []
        result = account(app).ask(uuid4(), "summary", {"blocks": {}}, "JSON", allowed)
        readers[0].result(timeout=3)
    assert result.status == "ready"
    assert "Обработка 40 документов" in app.messages[-1].text


@pytest.mark.parametrize(
    "bad",
    ["\0", "\ud800", float("nan"), float("inf")],
    ids=["nul", "surrogate", "nan", "infinite"],
)
def test_invalid_paid_reply_preserves_reminder(tmp_path: Path, bad: object) -> None:
    from typing import Any

    from tests.integration.article_site import download
    from tests.integration.test_task_article_plans import linked_plan
    from tests.integration.test_task_summaries import PAGE

    class Broken(Analyst):
        def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
            return {**super().answer(blocks), "extra": [{"nested": bad}]}

    model = Broken()
    app = Scenario(tmp_path, provider=model.provider)
    app.click(linked_plan(app), "Сохранить статью и задачу")
    download(app, lambda _: PAGE)
    assert analyze(app)
    assert "Нужна проверка" in app.messages[-1].text
    app.restart()
    assert not analyze(app) and len(model.inputs) == 1
    assert "Потрачено $0,02\nРезерв $0,00" in app.message("/budget", 50).text
    (alarm,) = app.tick("2026-10-06T17:00Z")
    assert "Прочитать статью" in alarm.text


@pytest.mark.parametrize("known", [True, False], ids=["known", "reported"])
def test_overrun_needs_matching_confirmation(tmp_path: Path, known: bool) -> None:
    from typing import Any
    from uuid import uuid4

    from tests.integration.ai_stub import completed
    from tests.integration.test_task_ai import account

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        if not known:
            raise TimeoutError
        return completed({"ok": True}, 0, 3)

    app = Scenario(
        tmp_path,
        provider=Provider(
            (Model("sample", "Standard", Decimal(0), output_rate=Decimal("0.01")),),
            exchange,
        ),
    )
    ai = account(app)
    job = uuid4()
    assert (
        ai.ask(job, "summary", {}, "JSON", lambda db: True, max_output=2).status
        == "review"
    )
    command = f"/ai сверка {job.hex} 0,03"
    confirmation = "сверка"
    if not known:
        assert "/ai перерасход" in app.message(command, 2).text
        app.restart()
        app.message(command, 2)
        app.click(app.message("/ai", 10), "Очередь")
        assert "/ai перерасход" in app.messages[-1].text
        confirmation = "перерасход"
    assert "Расход сверён" not in app.message(f"/ai {confirmation} {job.hex} 0", 3).text
    assert "Платные запросы остановлены" in app.message("/budget", 4).text
    assert ai.cost(job) == (Decimal("0.03"), Decimal(0))
    assert "Расход сверён" in app.message(f"/ai {confirmation} {job.hex} 0,03", 5).text
    assert ai.enabled()
    assert "Остаток $14,97" in app.message("/budget", 6).text


@pytest.mark.parametrize(
    "reference",
    [
        "Inbox/Личное.md",
        r"Folder\Classified.txt",
        "www.example.invalid/?token=test",
        "t.me/example?key=synthetic",
    ],
    ids=["relative", "windows", "www", "telegram"],
)
def test_development_keeps_references_local(tmp_path: Path, reference: str) -> None:
    from tests.integration.test_task_mixed import ProviderCapture

    wire = ProviderCapture({"ideas": ["Проверить пример."]})
    app = Scenario(tmp_path, provider=wire.provider("Advanced"))
    app.click(app.message("/note Пример " + reference), "Открыть заметку")
    app.click(app.messages[-1], "Развить мысль")
    assert not wire.bodies
    assert "Остаток $15,00" in app.message("/budget", 4).text


def test_pending_owner_retry_does_not_starve_or_spam_summaries(tmp_path: Path) -> None:
    from uuid import uuid4

    from tests.integration.test_task_ai import account
    from tests.integration.test_task_summaries import FACT

    model = Analyst()
    app = Scenario(
        tmp_path,
        provider=Provider(
            (
                Model("sample", "Standard", Decimal("0.02")),
                Model("other", "Advanced", Decimal("0.08")),
            ),
            model.exchange,
        ),
    )
    article(app)
    ai = account(app)
    assert (
        ai.ask(
            uuid4(),
            "structure",
            {"blocks": {}},
            "JSON",
            lambda db: True,
            validate=lambda reply: False,
        ).status
        == "approval"
    )
    app.click(app.message("/ai", 10), "Очередь")
    app.click(app.messages[-1], "Доплатить до $0,08")
    assert analyze(app)
    assert not analyze(app)
    assert FACT in app.messages[-1].text
    assert len(model.inputs) == 2


def test_cancelled_first_summary_can_request_new_quote(tmp_path: Path) -> None:
    from tests.integration.test_task_summaries import FACT, queue

    app = Scenario(tmp_path)
    article(app)
    original = app.messages[-1]
    model = Analyst()
    app.provider = model.provider
    app.restart()
    app.click(original, "Конспект")
    old = app.messages[-1]
    app.click(old, "Создать конспект")
    queue(app)
    app.click(app.messages[-1], "Открыть конспект 1")
    app.click(app.messages[-1], "Отменить конспект")
    app.restart()
    app.click(old, "Создать конспект")
    assert not analyze(app)
    app.click(original, "Конспект")
    assert "$0,02" in app.messages[-1].text
    app.click(app.messages[-1], "Создать конспект")
    assert analyze(app) and FACT in app.messages[-1].text
    assert len(model.inputs) == 1 and not analyze(app)


@pytest.mark.parametrize(
    ("original", "translation"),
    [
        ("Monitor showed 40 bpm.", "Монитор показал 40 МПа."),
        ("Gate closed at 9 PM.", "Ворота закрыли в 9 AM."),
    ],
    ids=["unit", "time"],
)
def test_translation_cannot_substitute_units(
    tmp_path: Path, original: str, translation: str
) -> None:
    from typing import Any

    from tests.integration.article_site import response

    class Translated(Analyst):
        def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
            return {
                "claims": [
                    {"block": key, "text": text, "translation": translation}
                    for key, text in blocks.items()
                    if text == original
                ]
            }

    app = Scenario(tmp_path, provider=Translated().provider)
    article(app, response(f"<article><p>{original}</p></article>"))
    assert analyze(app)
    assert "Нужна проверка" in app.messages[-1].text
    assert translation not in app.messages[-1].text
    app.click(app.messages[-1], "Показать фрагмент")
    assert original in app.messages[-1].text


def test_markdown_preserves_price_and_percentage(tmp_path: Path) -> None:
    from typing import Any

    from tests.integration.article_site import response

    price, share = "Стоимость $12.", "Доля составила 95%."

    class Numeric(Analyst):
        def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
            return {
                "claims": [{"block": key, "text": text} for key, text in blocks.items()]
            }

    model = Numeric()
    app = Scenario(tmp_path, provider=model.provider)
    article(app, response(f"<article><p>{price}</p><p>{share}</p></article>"))
    assert analyze(app)
    assert price in model.inputs[0] and share in model.inputs[0]
    card = app.messages[-1]
    assert price in card.text and "Цитаты проверены" in card.text
    app.click(card, "Читать конспект")
    app.click(app.messages[-1], "Фрагмент 2")
    assert share in app.messages[-1].text


def test_two_citations_one_paragraph_survive_regeneration_and_restore(
    tmp_path: Path,
) -> None:
    from typing import Any

    from tests.integration.article_site import download, response
    from tests.integration.test_task_summaries import FACT, LIMIT, PAGE
    from tests.integration.test_task_versions import CHECK, SAVE

    class Separate(Analyst):
        def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
            quotes = (FACT, LIMIT) if len(self.inputs) == 1 else (LIMIT,)
            return {
                "claims": [
                    {"block": key, "text": quote}
                    for key, text in blocks.items()
                    for quote in quotes
                    if quote in text
                ]
            }

    model = Separate()
    app = Scenario(tmp_path, provider=model.provider)
    article(
        app, response(f"<article><p>{FACT} {'Контекст. ' * 285}{LIMIT}</p></article>")
    )
    saved = app.messages[-1]
    assert analyze(app)
    first = app.messages[-1]
    app.click(first, "Читать конспект")
    page = app.messages[-1]
    app.click(first, "Создать заново")
    app.click(app.messages[-1], "Подтвердить повтор")
    assert analyze(app)
    app.click(app.messages[-1], "Сравнить")
    app.click(app.messages[-1], "Объединить")
    app.click(app.messages[-1], "К карточке")
    second = app.messages[-1]
    app.click(saved, CHECK)
    download(app, lambda _: PAGE)
    from tests.integration.scenario import visible

    while "Далее" in visible(app.messages[-1]):
        app.click(app.messages[-1], "Далее")
    app.click(app.messages[-1], SAVE)
    app.click(saved, "История версий")
    app.click(app.messages[-1], "Версия 1")
    app.click(app.messages[-1], "Восстановить")
    while "Далее" in visible(app.messages[-1]):
        app.click(app.messages[-1], "Далее")
    app.click(app.messages[-1], "Подтвердить восстановление")
    app.provider = None
    app.restart()
    for origin, label, claim in [
        (page, "Фрагмент 1", FACT),
        (page, "Фрагмент 2", LIMIT),
        (second, "Показать фрагмент", LIMIT),
    ]:
        app.click(origin, label)
        assert claim in app.messages[-1].text and "Версия 1" in app.messages[-1].text


def test_keep_both_preserves_conflicting_yaml(tmp_path: Path) -> None:
    from tests.integration.test_task_summaries import LIMIT

    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    article(app)
    assert analyze(app)
    (file,) = (tmp_path / "05 Конспекты").glob("*.md")
    edit = "Сверить размер выборки с приложением."
    file.write_text(
        file.read_text().replace("limitation: " + LIMIT, "limitation: " + edit)
    )
    assert edit in file.read_text()
    app.click(app.messages[-1], "Создать заново")
    app.click(app.messages[-1], "Подтвердить повтор")
    assert analyze(app)
    app.click(app.messages[-1], "Сравнить")
    app.click(app.messages[-1], "Сохранить оба")
    assert "limitation: " + edit in file.read_text()
    assert "limitation: " + LIMIT in file.read_text()
    assert all(edit not in text for text in model.inputs)


def test_report_totals_include_cost_but_not_wait_for_replaced_summary(
    tmp_path: Path,
) -> None:
    import asyncio

    from tests.integration.article_site import process
    from tests.integration.test_task_bulk import menu
    from tests.integration.test_task_forwards import HIDDEN
    from tests.integration.test_task_summaries import FACT
    from tests.test_capture import incoming

    app = Scenario(tmp_path, provider=Analyst().provider)
    app.click(menu(app), "Начать сбор")
    end = app.messages[-1]
    app.feed(incoming(text=FACT, message_id=10, forward_origin=HIDDEN))
    assert asyncio.run(process(app)) and analyze(app)
    app.click(end, "Завершить сбор")
    report = app.messages[-1]
    app.click(report, "Открыть материалы")
    app.click(app.messages[-1], "1. Конспект")
    app.click(app.messages[-1], "Создать заново")
    app.click(app.messages[-1], "Подтвердить повтор")
    assert analyze(app)
    app.click(app.messages[-1], "Сравнить")
    app.click(app.messages[-1], "Объединить")
    app.click(report, "Открыть материалы")
    assert "Готово — 1 · Ожидают — 0" in app.messages[-1].text
    assert "Расходы на AI — $0,04" in app.messages[-1].text
