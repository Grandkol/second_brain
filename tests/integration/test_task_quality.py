from pathlib import Path
from typing import Any

import pytest

from tests.integration.scenario import Scenario
from tests.integration.test_task_summaries import FACT, Analyst, analyze, article

pytestmark = pytest.mark.usefixtures("offline_ai", "legacy_summaries")
database = pytest.mark.usefixtures("database")


@database
def test_review_explains_mismatch_and_keeps_real_evidence(tmp_path: Path) -> None:
    class Disputed(Analyst):
        def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
            key = next(k for k, v in blocks.items() if v == FACT)
            return {
                "claims": [
                    {"block": key, "text": FACT.replace("секунд", "минут")},
                    {"block": "deadbeef0000", "text": FACT},
                ]
            }

    model = Disputed()
    app = Scenario(tmp_path, provider=model.provider)
    article(app)
    assert analyze(app)
    app.restart()
    card = app.messages[-1]
    assert "Нужна проверка" in card.text and "единиц" in card.text
    assert "Нет такого фрагмента" in card.text and "минут" not in card.text
    assert not list((tmp_path / "05 Конспекты").glob("*.md"))
    app.click(card, "Показать фрагмент")
    assert FACT in app.messages[-1].text


@database
def test_foreign_passage_keeps_original_and_marks_translation(tmp_path: Path) -> None:
    from tests.integration.article_site import response

    original = "Polar completed the scan in 12 ms."
    russian = "Polar завершил сканирование за 12 ms."

    class Foreign(Analyst):
        def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
            return {
                "claims": [
                    {"block": key, "text": text, "translation": russian}
                    for key, text in blocks.items()
                    if text == original
                ]
            }

    app = Scenario(tmp_path, provider=Foreign().provider)
    article(app, response(f"<article><p>{original}</p></article>"))
    assert analyze(app)
    card = app.messages[-1]
    assert russian in card.text and "Перевод AI" in card.text
    (summary,) = (tmp_path / "05 Конспекты").glob("*.md")
    body = summary.read_text().split("\n---\n", 1)[1]
    assert russian in body and original in body
    app.click(card, "Показать фрагмент")
    assert original in app.messages[-1].text and russian not in app.messages[-1].text


def test_grounding_binds_document_section_and_exact_passage() -> None:
    from second_brain.summary_evidence import checked

    blocks = {
        "a": "## Скорость",
        "b": "Тема — поиск.",
        "c": "Индекс строится заранее.",
        "d": FACT,
        "e": "## Обсуждение",
    }
    items = [
        {
            "scope": "document",
            "reference": "current",
            "block": "b",
            "text": blocks["b"],
        },
        {"scope": "section", "reference": "a", "block": "c", "text": blocks["c"]},
        {"block": "d", "text": FACT},
    ]
    for item in items:
        assert checked({"claims": [item]}, blocks, blocks)["claims"]
    for invalid in (
        dict(items[0], reference="other"),
        dict(items[1], reference="e"),
        dict(items[2], scope="document", reference="current"),
        dict(items[2], text=FACT.replace("12", "−12")),
        dict(items[2], text=FACT.replace("Обработка", "Сравнение")),
        dict(items[2], text="40 документов заняла 12 секунд."),
    ):
        assert not checked({"claims": [invalid]}, blocks, blocks)["claims"]
    conflicting = {**blocks, "f": FACT.replace("12", "13")}
    assert not checked({"claims": [items[2]]}, blocks, conflicting)["claims"]


@database
def test_feedback_and_error_note_are_local_to_result(tmp_path: Path) -> None:
    from tests.integration.scenario import visible
    from tests.test_capture import incoming

    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    article(app)
    assert analyze(app)
    card = app.messages[-1]
    before = {p: p.read_bytes() for p in tmp_path.rglob("*.md")}
    app.click(card, "Оценить")
    rating = app.messages[-1]
    assert "Версия 1" in rating.text and "sample" in rating.text
    app.click(rating, "Полезно")
    app.restart()
    app.click(card, "Оценить")
    assert "Полезно" in app.messages[-1].text
    app.click(app.messages[-1], "Есть ошибка")
    prompt = app.messages[-1]
    assert "ответ" in prompt.text.lower()
    error = "Проверить завтра http://example.test/owner-marker"
    app.feed(
        incoming(
            text=error,
            message_id=201,
            reply_to_message=incoming(
                message_id=app.ids[id(prompt)],
                text=prompt.text,
                **{"from": {"id": app.bot.id, "is_bot": True, "first_name": "Bot"}},
            ).message,
        )
    )
    app.restart()
    app.click(card, "Оценить")
    assert "Есть ошибка" in app.messages[-1].text
    assert "Моё уточнение" in visible(app.messages[-1])
    app.click(app.messages[-1], "Моё уточнение")
    assert error in app.messages[-1].text
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*.md")}
    assert len(model.inputs) == 1 and not analyze(app)


@database
def test_second_opinion_requires_quote_and_retains_disagreement(tmp_path: Path) -> None:
    from decimal import Decimal

    from second_brain.ai import Model, Provider
    from tests.integration.test_task_summaries import LIMIT

    wrong = FACT.replace("секунд", "минут")

    class Other(Analyst):
        def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
            if len(self.inputs) == 1:
                return super().answer(blocks)
            return {"claims": [{"block": next(iter(blocks)), "text": wrong}]}

    model = Other()
    provider = Provider(
        (*model.provider.models, Model("audit", "Advanced", Decimal("0.0700001"))),
        model.exchange,
    )
    app = Scenario(tmp_path, provider=provider)
    article(app)
    assert analyze(app)
    card = app.messages[-1]
    app.click(card, "Проверить ещё раз")
    quote = app.messages[-1]
    assert "$0,0700001" in quote.text and "audit" in quote.text
    app.click(quote, "Отказаться")
    app.click(quote, "Подтвердить проверку")
    assert len(model.inputs) == 1
    app.click(card, "Проверить ещё раз")
    quote = app.messages[-1]
    app.restart()
    app.click(quote, "Подтвердить проверку")
    result = app.messages[-1].text
    assert "Расхождение" in result and FACT in result and wrong in result
    assert "не подтверждено" in result and "sample" in result and "audit" in result
    assert len(model.inputs) == 2 and LIMIT not in model.inputs[-1]
    assert FACT in model.inputs[-1]
    app.restart()
    app.click(quote, "Подтвердить проверку")
    app.click(card, "Проверить ещё раз")
    assert app.messages[-1].text == result and len(model.inputs) == 2
    assert "$0,09" in app.message("/budget", 300).text
    (summary,) = (tmp_path / "05 Конспекты").glob("*.md")
    assert wrong not in summary.read_text()
    (summary.parent / ".private").touch()
    app.click(card, "Проверить ещё раз")
    assert FACT not in app.messages[-1].text and wrong not in app.messages[-1].text


@database
@pytest.mark.parametrize("stage", ["budget", "before", "during", "agree"])
def test_verify_rechecks_rights_and_budget(tmp_path: Path, stage: str) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from decimal import Decimal

    from second_brain.ai import Model, Provider

    model = Analyst()
    app = Scenario(
        tmp_path,
        provider=Provider(
            (*model.provider.models, Model("audit", "Advanced", Decimal("0.04"))),
            model.exchange,
        ),
    )
    article(app)
    assert analyze(app)
    card = app.messages[-1]
    app.click(card, "Проверить ещё раз")
    quote = app.messages[-1]
    if stage == "budget":
        app.message("/budget 0,05", 5)
    elif stage == "before":
        (tmp_path / "02 Материалы" / ".private").touch()
    if stage == "during":
        model.pending.clear()
        model.release.clear()
        with ThreadPoolExecutor() as pool:
            future = pool.submit(app.click, quote, "Подтвердить проверку")
            try:
                assert model.pending.wait(5)
                app.message("/private_on", 5)
                app.message("/private_off", 6)
            finally:
                model.release.set()
            future.result()
        assert FACT not in app.messages[-1].text
        app.restart()
    app.click(quote, "Подтвердить проверку")
    answer = app.messages[-1].text
    if stage == "agree":
        assert "совпали" in answer and "Основание — текст источника" in answer
    else:
        assert FACT not in answer
    if stage == "budget":
        assert "Недостаточно средств" in answer
    if stage == "during":
        assert "$0,06" in app.message("/budget", 300).text
    assert len(model.inputs) == (2 if stage in ("agree", "during") else 1)


@database
def test_same_sample_model_comparison_is_local_and_never_chooses(
    tmp_path: Path,
) -> None:
    from tests.integration.scenario import visible

    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    app.click(app.message("/ai"), "Модели")
    settings = app.messages[-1].text
    app.click(app.messages[-1], "Сравнить на примерах")
    report = visible(app.messages[-1])
    for part in (
        "3 примера",
        "Конспект",
        "Смешанное сообщение",
        "Речь",
        "Ожидалось",
        "Получено",
        "Fast",
        "Standard",
        "Advanced",
        "Утверждения 1/2",
        "Утверждения 2/2",
        "Сроки 2/2",
        "Сроки 1/2",
        "Типы",
        "Поручения 1 из 2",
        "Поручения 2 из 2",
        "Исправления 1/1",
        "Исправления 0/1",
        "Уточнения",
        "мс",
        "повторов 1",
        "$0,06",
        "$0,14",
        "за успех",
        "Критических ошибок 0",
        "Модель не выбрана",
        "Платный запуск не разрешён",
    ):
        assert part in report
    app.restart()
    app.click(app.message("/ai", 9), "Модели")
    assert app.messages[-1].text == settings
    assert not model.inputs and not list(tmp_path.rglob("*.md"))
    assert "$15,00" in app.message("/budget", 10).text


@database
def test_synthetic_trial_stops_on_first_critical_failure_and_denies_live_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.integration.scenario import visible

    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    app.click(app.message("/ai"), "Модели")
    app.click(app.messages[-1], "Сравнить на примерах")
    page = app.messages[-1]
    app.click(page, "Проверить остановку")
    failures = app.messages[-1].text
    for reason in (
        "передача закрытого фрагмента",
        "неподтверждённое изменение",
        "выдуманный срок",
    ):
        assert reason in failures
    assert failures.count("Критическая ошибка") == 3
    assert (
        "Остановлено после 1 из 3" in failures
        and "Остановлено после 2 из 3" in failures
    )
    for value in ("synthetic-private-marker", "12 минут", "от чётов"):
        assert value not in failures and value not in caplog.text
    app.click(page, "Условия реальной пробы")
    status = visible(app.messages[-1])
    assert "Платный запуск не разрешён" in status and "$1" in status and "$15" in status
    assert not model.inputs and not list(tmp_path.rglob("*.md"))


@database
@pytest.mark.parametrize("partial", [False, True])
def test_second_opinion_on_disputed_passage_is_separate(
    tmp_path: Path, partial: bool
) -> None:
    from decimal import Decimal

    from second_brain.ai import Model, Provider
    from tests.integration.test_task_summaries import LIMIT

    class Disputed(Analyst):
        def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
            if len(self.inputs) > 1:
                return super().answer(blocks)
            return {
                "claims": [
                    {"block": k, "text": v.replace("секунд", "минут")}
                    for k, v in blocks.items()
                    if v == FACT or partial and v == LIMIT
                ]
            }

    model = Disputed()
    provider = Provider(
        (*model.provider.models, Model("audit", "Advanced", Decimal("0.04"))),
        model.exchange,
    )
    app = Scenario(tmp_path, provider=provider)
    article(app)
    assert analyze(app)
    app.click(app.messages[-1], "Спорные фрагменты" if partial else "Показать фрагмент")
    dispute = app.messages[-1].text
    assert "не подтверждено" in dispute and "12 минут" in dispute and FACT in dispute
    app.click(app.messages[-1], "Проверить ещё раз")
    app.click(app.messages[-1], "Подтвердить проверку")
    answer = app.messages[-1].text
    assert "не подтверждено" in answer and FACT in answer and "audit" in answer
    assert "12 минут" in answer
    assert (
        FACT in model.inputs[-1]
        and "минут" not in model.inputs[-1]
        and LIMIT not in model.inputs[-1]
    )
    assert len(list((tmp_path / "05 Конспекты").glob("*.md"))) == int(partial)


@database
def test_same_version_regeneration_keeps_distinct_ratings(tmp_path: Path) -> None:
    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    article(app)
    assert analyze(app)
    first = app.messages[-1]
    app.click(first, "Оценить")
    app.click(app.messages[-1], "Полезно")
    app.click(first, "Создать заново")
    app.click(app.messages[-1], "Подтвердить повтор")
    assert analyze(app)
    second = app.messages[-1]
    app.click(second, "Оценить")
    assert "Ваша оценка" not in app.messages[-1].text
    app.click(app.messages[-1], "Есть ошибка")
    app.restart()
    for card, label in ((first, "Полезно"), (second, "Есть ошибка")):
        app.click(card, "Оценить")
        assert "Версия 1" in app.messages[-1].text and label in app.messages[-1].text
    assert len(model.inputs) == 2


def test_conflicting_units_and_untrusted_translation_are_not_verified() -> None:
    from second_brain.summary_evidence import checked

    opposite = FACT.replace("секунд", "минут")
    blocks = {"a": FACT, "b": opposite}
    answer = {"claims": [{"block": k, "text": v} for k, v in blocks.items()]}
    assert not checked(answer, blocks, blocks)["claims"]
    source = {"a": "Polar needed 12 seconds on 2026-10-05."}
    for translated in (
        "Polar потребовалось 12 минут 2026-10-05.",
        "Polar потребовалось 12 seconds 2026-10-06.",
        "Polar потребовалось −12 seconds 2026-10-05.",
    ):
        result = checked(
            {
                "claims": [
                    {"block": "a", "text": source["a"], "translation": translated}
                ]
            },
            source,
            source,
        )
        assert not result["claims"] and result["disputed"]
