"""Frozen classification holdout for real MiniLM, independent of the exact-match set.

HISTORY contains distinct, individual owner confirmations in one synthetic
Vault. Keep them separate from the 40 evaluation notes. No aliases, approved
rules, existing labels, live providers or tuning. Required values are the
entire allowed set. Contextual cases have only a partial dictionary cue in
the text, never an exact leaf, root or tag. Each cue fits two sibling leaves.
Do not pass expected labels, group numbers or the split to the classifier.
"""

from typing import NamedTuple

VOCAL = "Аудио/Запись вокала"
LECTURE = "Аудио/Запись лекций"
RAIL = "Travel/Train tickets"
FERRY = "Travel/Ferry tickets"
CLOTH = "Печать/Рисунок на ткани"
CERAMIC = "Печать/Рисунок на посуде"

CATEGORIES = (
    "Аудио",
    VOCAL,
    LECTURE,
    "Travel",
    RAIL,
    FERRY,
    "Печать",
    CLOTH,
    CERAMIC,
)
TAGS = ("метроном", "укулеле", "Interrail", "QR-код", "фарфор", "акрил")


class Case(NamedTuple):
    text: str
    categories: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    kind: str = "note"
    private: bool = False


HISTORY = (
    Case("Настроили микрофон для пения солистки в студии.", (VOCAL,)),
    Case("Дубль припева у певца получился чище с поп-фильтром.", (VOCAL,)),
    Case("Студийный микрофон зафиксировал голос певицы поверх минусовки.", (VOCAL,)),
    Case("Во время исполнения песни у микрофона слышны вдохи.", (VOCAL,)),
    Case("Петличка преподавателя в большой аудитории гасит шум студентов.", (LECTURE,)),
    Case("Сохранили выступление профессора перед студентами университета.", (LECTURE,)),
    Case("Как записать голос преподавателя и вопросы из аудитории?", (LECTURE,)),
    Case(
        "Микрофон на кафедре в университете передаёт объяснения профессора.", (LECTURE,)
    ),
    Case("We booked a sleeper berth for the overnight train.", (RAIL,)),
    Case("At the railway station we reserved coach seats for the express.", (RAIL,)),
    Case("The rail pass covers one seat on a high-speed train.", (RAIL,)),
    Case("Buying a sleeper reservation at the train station.", (RAIL,)),
    Case("Boarding passes for the ferry crossing to the island.", (FERRY,)),
    Case("We paid for a return sailing from the harbour by car ferry.", (FERRY,)),
    Case("Booking the island ferry online includes space on the car deck.", (FERRY,)),
    Case("The ferry fare covers a cabin and a vehicle on the lower deck.", (FERRY,)),
    Case("Шелкография на хлопковой футболке пережила стирку.", (CLOTH,)),
    Case("Изображение на хлопковой сумке закрепили утюгом.", (CLOTH,)),
    Case("Перенос узора на футболку с помощью термопресса.", (CLOTH,)),
    Case("Стойкая краска для орнамента на хлопковой одежде.", (CLOTH,)),
    Case(
        "После обжига на керамической кружке проявился узор.", (CERAMIC,), private=True
    ),
    Case("Перенос изображения на чашку под глазурью.", (CERAMIC,), private=True),
    Case(
        "Глазурь защитила орнамент на керамической тарелке.", (CERAMIC,), private=True
    ),
    Case(
        "Обжиг чашки в печи после нанесения цветной деколи.", (CERAMIC,), private=True
    ),
)

CONTEXTUAL = (
    Case("Запись песни в студии — как убрать дыхание солистки у микрофона?", (VOCAL,)),
    Case("Запись припева поверх минусовки, второй дубль певца.", (VOCAL,)),
    Case("Запись выступления преподавателя для студентов в аудитории.", (LECTURE,)),
    Case("Запись университетского занятия через петличку профессора.", (LECTURE,)),
    Case("Buying tickets for a sleeper on the overnight express.", (RAIL,)),
    Case("Railway tickets with assigned seats in the first coach.", (RAIL,)),
    Case("Return tickets for the island crossing, including car deck space.", (FERRY,)),
    Case("Booked cabin tickets for the sailing from the harbour.", (FERRY,)),
    Case("Рисунок на хлопковой футболке после нескольких стирок.", (CLOTH,)),
    Case("Термопресс переносит рисунок на хлопковую сумку.", (CLOTH,)),
    Case("Рисунок на керамической чашке под слоем глазури.", (CERAMIC,), private=True),
    Case("Цветной рисунок на кружке после обжига в печи.", (CERAMIC,), private=True),
)

EXACT = (
    Case("Запись вокала для первого сингла", (VOCAL,)),
    Case("Запись лекций для заочного отделения", (LECTURE,)),
    Case("Train tickets for two adults", (RAIL,)),
    Case("Ferry tickets sold at the pier", (FERRY,)),
    Case("Рисунок на ткани по эскизу художника", (CLOTH,)),
    Case("Рисунок на посуде в народном стиле", (CERAMIC,), private=True),
    Case("Метроном помогает держать темп", tags=("метроном",)),
    Case("Настройка струн укулеле", tags=("укулеле",)),
    Case("Interrail pass validity in June", tags=("Interrail",)),
    Case("QR-код для входа в музей", tags=("QR-код",)),
    Case("Фарфор из старинной коллекции", tags=("фарфор",), private=True),
    Case("Акрил для работы на холсте", tags=("акрил",)),
)
CLEAR = CONTEXTUAL + EXACT

REVIEW = (
    # Broad dictionary cue but no reliable choice of branch.
    Case("Запись нужна к вечеру, место пока не выбрали."),
    Case("Two tickets for the weekend, date to be confirmed."),
    Case("Рисунок для подарка, материал пока не определён."),
    # Similar themes but no independent dictionary cue.
    Case("Микрофон для сольной партии певца в студии. #пение"),
    Case("Professor speaking in the university auditorium. #lecture"),
    Case("Reserve a sleeper berth for the overnight express. #railway"),
    Case("Cabin for two on the island ferry. #sailing"),
    Case("Термопресс для хлопковой футболки. #текстиль"),
    # Only private history supports this interpretation in the open scope.
    Case("Рисунок на чашке из керамики перед обжигом."),
    Case("Подглазурный рисунок на тарелке из мастерской."),
)

SKIP = (
    Case("Забрать укулеле из ремонта", kind="task"),
    Case("Купить акрил в магазине", kind="task", private=True),
    Case("Отнести метроном соседу", kind="task"),
    Case("Запись лекций на этой неделе", kind="digest"),
    Case("Ferry tickets and train tickets", kind="summary"),
    Case("Рисунок на посуде из мастерской", kind="summary", private=True),
)
