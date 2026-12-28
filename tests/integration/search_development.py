"""Compare cosine cutoffs on independent synthetic examples, outside CI."""

from csv import DictReader
from pathlib import Path

import pytest

from second_brain.embeddings import profile
from second_brain.search_switch import preflight
from tests.integration.scenario import Scenario
from tests.integration.test_task_search import record, search

UNANSWERED = (
    "как выбрать струны для акустической гитары",
    "чем вывести следы чернил с ковра",
    "где урок по обработке глины на гончарном круге",
    "скидки на прокат горных лыж",
    "можно ли взять кошку в салон самолёта",
    "расписание автобусных рейсов до морского порта",
    "как настроить стереозвук в домашнем кинотеатре",
    "что добавить в начинку для вареников",
    "в какой обуви бегать кросс",
    "почему телефон перегревается при зарядке",
    "бесплатный редактор нот для хора",
    "чем склеить разбитую кружку",
    "как привить грушу весной",
    "ссылка на курс по архитектуре средневековых замков",
    "когда виден метеорный поток",
    "how to measure air pressure in a car tire",
    "kitchen cabinet hinges replacement",
    "earliest ferry to the island",
    "growing tomatoes from seed on a windowsill",
    "guide to identifying wild mushrooms",
    "can I watch the documentary with audio description",
    "where to recycle an old laptop",
    "what tools are needed for weaving baskets",
    "why is the fridge leaking",
    "where to learn ice skating in summer",
    "a guide to reading nautical charts",
    "how to install a new font on a tablet",
    "tutorial on making origami birds",
    "early history of the steam engine",
    "where can I rent hiking poles",
)


@pytest.mark.usefixtures("database", "offline_ai")
def test_compare_minilm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEARCH_MODEL", "minilm")
    model = profile("minilm")
    preflight(model)
    with Path(__file__).with_suffix(".tsv").open(encoding="utf-8") as source:
        rows = list(DictReader(source, delimiter="\t"))
    for i, row in enumerate(rows):
        record(
            tmp_path / f"{i}.md",
            f"## {row['heading']}\n\n{row['abstract']}",
            f"title: {row['title']}\n",
        )

    app = Scenario(tmp_path)
    cases = rows + [{"query": t, "group": "rejected"} for t in UNANSWERED]
    print("body heading ru_ru ru_en en_ru rejected")
    for body, heading in (
        (0.42, 0.42),
        (0.48, 0.48),
        (0.50, 0.50),
        (model.threshold, model.heading_threshold),
    ):
        monkeypatch.setattr(model, "threshold", body)
        monkeypatch.setattr(model, "heading_threshold", heading)
        results = {"ru_ru": 0, "ru_en": 0, "en_ru": 0, "rejected": 0}
        for item in cases:
            cards = search(app, "/search " + item["query"])
            assert cards and all(
                "недоступ" not in c.text and "неполн" not in c.text for c in cards
            )
            if item["group"] == "rejected":
                hit = cards[0].text.startswith("Совпадений нет")
            else:
                hit = any(
                    all(item[key] in block for key in ("title", "heading", "abstract"))
                    for block in cards[0].text.split("\n\n")[1:6]
                )
            results[item["group"]] += int(hit)
        print(f"{body:.2f}", f"{heading:.2f}", *results.values(), flush=True)
