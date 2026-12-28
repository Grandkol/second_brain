"""Supplemental blind retrieval cases with independent synthetic passages."""

from pathlib import Path
from unittest.mock import patch

from tests.integration import search_corpus

RU_RU = """Откуда по утрам берётся туман в низинах?|Метеостанция в долине|На рассвете|За ночь влажный воздух в низине остывает до точки росы, и к утру образуется туман.
Была статья, как состыковать рисунок на обоях|Ремонт в гостиной|Раскрой|Прежде чем отрезать следующую полосу обоев, совместите узор с предыдущей полосой.
Что делать, если принтер тянет сразу несколько листов?|Офисная техника|Подача бумаги|При захвате двух листов за раз выньте стопку из лотка, распушите её веером и положите обратно.
зачем на плане местности кривые линии с цифрами|Школа ориентирования|Чтение карты|Горизонтали на топографической карте соединяют точки одной высоты. Числа на линиях показывают высоту в метрах.
Чем склеить развалившийся корешок книги?|Заметки переплётчика|Материалы|Для ремонта книжного корешка нужен эластичный переплётный клей.
Как свернуть буррито, чтобы начинка не вываливалась?|Ужин на двоих|Сборка|Чтобы начинка осталась внутри буррито, загните боковые края лепёшки и скатайте её в плотный рулет.
Где я хотел попробовать скалолазание?|Вертикаль|Мой комментарий|Записаться на пробное занятие на скалодроме у старого вокзала.
Куда принести почтовые марки на обмен?|Воскресные встречи|Мой комментарий|Обменяться марками с другими филателистами можно в клубе на Садовой, дом семь."""

RU_EN = """Как понять, что доски уже высохли и можно делать мебель?|Timber workshop|Before assembly|Check the moisture content of the boards with a meter to see if the wood is dry enough for furniture.
Где была инструкция, как сделать из нескольких страниц один PDF?|Desktop tools|Combining files|To merge separate pages into a single PDF, drag them into the sidebar in reading order and export the document.
Почему свистит микрофон на сцене?|Live sound|Feedback|A stage microphone picking up its own amplified signal from a loudspeaker can cause a high-pitched whistle.
Ищу рецепт солёных лимонов|Pantry notes|Preserves|To preserve lemons in salt, cut them into quarters and pack them tightly in a jar with coarse salt.
Как убрать катышки с шерстяного свитера?|Knitwear guide|Maintenance|Gently run a sweater comb over the wool to remove the little balls of tangled fibres.
Прокат коньков для детей|Winter plaza|Мой комментарий|Ask the ice rink about skate rentals in children's sizes."""

EN_RU = """Why has my aquarium water turned green?|Дневник аквариумиста|Освещение|Избыток света способствует размножению микроскопических водорослей, из-за которых вода в аквариуме зеленеет.
Can I restore the original row order after sorting a spreadsheet by date?|Работа с таблицами|Исходный порядок|Перед сортировкой строк по дате добавьте столбец с порядковыми номерами, чтобы потом восстановить исходный порядок по этому столбцу.
Where can I get a suitcase wheel replaced?|Сервис для путешественников|Ремонт багажа|Заменить сломанное колесо чемодана можно в мастерской на первом этаже универмага.
How do I stop a rug from sliding on a wooden floor?|Интерьер без ремонта|Напольные покрытия|Противоскользящая подложка удержит коврик на месте даже на гладком паркете.
What makes popcorn pop?|Опыты на кухне|Под крышкой|При нагревании вода внутри кукурузного зерна превращается в пар. Под давлением оболочка лопается с хлопком.
Where can I learn to make stained glass on weekends?|Цветной свет|Мой комментарий|По субботам здесь отдельный мастер-класс по изготовлению витражей для начинающих."""

NEGATIVES = (
    "Как дельфины общаются друг с другом?",
    "Где проходит марафон по ночному городу?",
    "История появления компаса",
    "Как отличить следы зайца от беличьих?",
    "Ссылка на выкройки карнавальных масок",
    "What causes the northern lights?",
    "How do I make a sundial?",
    "Where can I listen to a podcast about dinosaurs?",
    "Which spices go into chai?",
    "How are hot air balloons steered?",
)

DISTRACTORS = (
    (
        "Метеостанция в долине",
        "На дороге",
        "В тумане на перевале видимость измеряли по расстоянию между сигнальными столбиками.",
    ),
    (
        "Ремонт в гостиной",
        "Расчёт",
        "Чтобы узнать количество рулонов обоев, измерьте высоту стен и периметр комнаты.",
    ),
    (
        "Копировальный центр",
        "Оборот",
        "При двусторонней печати принтер сам переворачивает лист.",
    ),
    (
        "Школа ориентирования",
        "Масштаб",
        "По масштабу карты можно вычислить длину маршрута на местности.",
    ),
    (
        "Воскресные встречи",
        "Выставка",
        "Коллекция почтовых марок с изображением паровозов заняла две витрины.",
    ),
    (
        "Timber workshop",
        "Surface finish",
        "Sand the boards along the grain before applying furniture wax.",
    ),
    (
        "Desktop tools",
        "Printing",
        "To print only selected pages of a PDF, enter a page range in the print dialog.",
    ),
    (
        "Live sound",
        "Setup",
        "Adjust the height of the microphone stand before the band takes the stage.",
    ),
    (
        "Pantry notes",
        "Drinks",
        "Mix fresh lemon juice with sugar and sparkling water for homemade lemonade.",
    ),
    (
        "Winter plaza",
        "Maintenance",
        "The shop by the ice rink sharpens hockey skates while you wait.",
    ),
    (
        "Дневник аквариумиста",
        "Кормление",
        "Остатки корма оседают на дно аквариума и загрязняют грунт.",
    ),
    (
        "Работа с таблицами",
        "Формат",
        "В настройках столбца можно изменить отображение даты в таблице.",
    ),
    (
        "Сервис для путешественников",
        "Камера хранения",
        "Сдать чемодан на хранение можно в автоматическую ячейку на вокзале.",
    ),
    (
        "Интерьер без ремонта",
        "Размеры",
        "Коврик под журнальным столиком должен выступать за его края.",
    ),
    (
        "Цветной свет",
        "Прогулка",
        "На экскурсии по особняку покажут старинные витражи парадной лестницы.",
    ),
)


def build(vault: Path) -> list[search_corpus.Case]:
    with patch.multiple(
        search_corpus,
        RU_RU=RU_RU,
        RU_EN=RU_EN,
        EN_RU=EN_RU,
        NEGATIVES=NEGATIVES,
        DISTRACTORS=DISTRACTORS,
    ):
        return search_corpus.build(vault)
