"""Fixed bilingual retrieval examples independent of development data."""

from pathlib import Path
from typing import NamedTuple
from uuid import NAMESPACE_URL, UUID, uuid5


class Target(NamedTuple):
    uid: UUID
    url: str
    section: str
    quote: str


class Case(NamedTuple):
    group: str
    query: str
    target: Target | None


# Each row contains an independent prompt, title, section and verbatim passage.
RU_RU = """Как задержать дождевую воду на участке?|Сад на склоне|Дренаж|Сбор дождевой воды с крыши в бочки помогает поливать сад в засуху.
Где почитать про хлеб без дрожжей?|Домашняя выпечка|Рецепт|Ржаной хлеб на закваске пекут без добавления дрожжей.
Чем очистить латунную ручку двери?|Старая квартира|Отделка|Для чистки дверных ручек из латуни годится мягкая паста из мела.
Как настроить тормоза велосипеда?|Городской транспорт|Мастерская|При регулировке велосипедных тормозов оставьте зазор между колодкой и ободом.
зимовка пчёл|Пасека за рекой|Ноябрь|Зимовка пчёл проходит спокойнее при хорошей вентиляции улья.
Убрать блики на фото за стеклом|В музее|Приёмы|Поляризационный фильтр уменьшит отражения при съёмке через стекло.
Как продлить жизнь срезанных цветов?|Полевой букет|Уход|Для сохранения свежести цветов в вазе ежедневно обновляйте срез стеблей.
Не помню, как упаковать посуду при переезде|Новый дом|Упаковка|При переезде каждую тарелку заверните отдельно и ставьте в коробку на ребро.
Где найти маршрут для прогулки с коляской?|Зелёный берег|Доступность|Прогулочная дорожка вдоль озера без ступенек подходит для детских колясок.
расписание парома|Поездка на остров|Транспорт|Летнее расписание парома включает два вечерних рейса.
Как высушить промокшие ботинки?|В походе|После дождя|Для просушки мокрой обуви выньте стельки и набейте ботинки газетами.
Как сохранить прогресс игры при смене телефона?|Поддержка игроков|Перенос|Синхронизация игровых сохранений через облако позволит продолжить игру на новом смартфоне.
Перешить джинсы в сумку|Швейная мастерская|Вторая жизнь|Из старых джинсов можно сшить сумку для покупок с карманом.
срок хранения сухих грибов|Запасы на зиму|Кладовая|Срок хранения сухих грибов в герметичной банке составляет один год.
Как сделать субтитры к ролику?|Короткий метр|Монтаж|Субтитры для видео добавляют в редакторе отдельной текстовой дорожкой.
Про выведение пятен от кофе|Уход за тканями|Прачечная|Свежие кофейные пятна на хлопке промойте прохладной водой.
Где схема для сборки воздушного змея?|Фестиваль ветра|Чертежи|Схема сборки воздушного змея показывает, как связать рейки крестом.
Как понять, что арбуз спелый?|На рынке|Выбор|У спелого арбуза большое жёлтое пятно на боку.
Про аренду байдарок на выходные|Набережная|Мой комментарий|Проверить цену проката байдарок на субботу и воскресенье.
Где можно научиться лепить из глины?|Клуб ремёсел|Мой комментарий|Хочу записаться на занятия по лепке из глины для начинающих."""

RU_EN = """Как уменьшить расход электричества холодильником?|Kitchen trials|Efficiency|Cleaning the refrigerator coils reduces electricity consumption.
Как сделать бумагу из макулатуры?|Studio notebook|Pulp|Make recycled paper by soaking scraps of old newspapers in water.
Как перевозить велосипед в поезде?|Rail guide|On board|Bicycles may travel on trains in a dedicated carriage with a bike reservation.
Как приготовить мороженое без машинки?|Summer treats|Method|Make ice cream without a machine by stirring the mixture as it freezes.
Восстановление случайно удалённых фотографий|Camera manual|Troubleshooting|Recover accidentally deleted photos from a memory card before taking new pictures.
Чем кормить уток в парке?|City wildlife|Diet|Green peas are suitable food for ducks at the park pond.
Как разложить палатку при сильном ветре?|Camp notes|Shelter|Pitch a tent in strong wind by securing the upwind corners first.
Ищу способ переслать большую папку по почте|Mail client|Attachments|Send a large folder by email as a link to a shared archive.
Как вывести звук с ноутбука на телевизор?|Home cinema|Connections|Route laptop audio to the television by selecting HDMI as the sound output.
Почему желтеют листья комнатных растений?|Indoor garden|Symptoms|Overwatering can turn the leaves of houseplants yellow.
Где послушать аудиокниги бесплатно?|Library guide|Digital loans|Borrow audiobooks for free with your public library card.
Как смазать скрипящие дверные петли?|Flat maintenance|Repairs|A drop of oil lubricates squeaky door hinges.
Где сдать старые батарейки?|Waste guide|Collection|Used batteries can be recycled at collection points in supermarkets.
Как научить собаку приносить мяч?|Puppy class|Practice|Teach your dog to fetch a ball by rewarding each return.
Чем заменить яйца в выпечке?|Vegan cooking|Substitutions|Mashed bananas can replace eggs in cake recipes.
Смена языка клавиатуры планшета|Tablet guide|Settings|Switch the keyboard language on your tablet by holding the space bar.
Как сделать резервную копию контактов?|Address book|Export|Back up your phone contacts by exporting them to a VCF file.
Чем известен музей часов?|Old town|Highlights|The clock museum is famous for its collection of mechanical cuckoo clocks.
Скидка студентам на билеты в театр|Box office|Мой комментарий|Ask about student discounts on theatre tickets.
Ссылка на уроки игры на укулеле|Music club|Мой комментарий|Save these ukulele lessons for absolute beginners."""

EN_RU = """How do I measure the depth of a river?|Полевой журнал|Методика|Глубину реки измеряют с лодки при помощи груза на размеченном шнуре.
How can I grow tomatoes on a balcony?|Городской огород|Рассада|Для выращивания помидоров на балконе подойдут низкорослые сорта.
How to fix a punctured bicycle tire?|Дорожный набор|Инструкция|Для ремонта прокола велосипедной камеры приклейте заплату к очищенному месту.
Where can I rent a wheelchair at the airport?|Пассажирам|Помощь|В аэропорту взять инвалидное кресло напрокат можно на стойке информации.
How can I digitize old VHS tapes?|Семейный архив|Запись|Для оцифровки старых видеокассет подключите видеомагнитофон к плате захвата.
Why does a sourdough starter smell like vinegar?|Хлебная лаборатория|Брожение|Резкий запах уксуса у хлебной закваски появляется при нехватке подкормки.
How do I remove candle wax from a carpet?|После праздника|Уборка|Воск от свечи на ковре охладите льдом и аккуратно соскоблите.
Where to watch birds in spring?|Тропы заповедника|Март|Весной наблюдать за птицами удобнее с вышки на краю болота.
How to play chess offline?|Карманные игры|Настройки|Играть в шахматы без интернета можно против встроенного компьютера.
How can I stop glasses fogging up?|Личная экипировка|Оптика|Чтобы очки не запотевали, нанесите специальный состав на линзы.
How to make a compost bin from pallets?|Летняя мастерская|Сборка|Компостный ящик можно собрать из четырёх деревянных поддонов.
How to tune a guitar by ear?|Домашние занятия|Упражнение|Настройка гитары на слух начинается со сравнения первой струны с камертоном.
How can I cancel a hotel reservation?|Выходные у моря|Бронирование|Отменить бронь номера в гостинице можно по ссылке из письма с подтверждением.
Which bus goes to the botanical garden?|Транспортный справочник|Маршруты|До ботанического сада ходит автобус номер семь.
How do I scan a document with my phone?|Мобильный офис|Файлы|Для сканирования документа камерой телефона откройте приложение заметок.
What should I pack for a picnic?|Обед на природе|Список|Возьмите на пикник плед, питьевую воду и контейнеры с едой.
How can I grow mushrooms at home?|Грибная ферма|Условия|Для выращивания вешенок дома нужен влажный субстрат из соломы.
How do I fold a fitted sheet?|Порядок в шкафу|Хранение|Чтобы сложить простыню на резинке, вложите её углы один в другой.
Where to buy spare parts for a sewing machine?|Мастер на районе|Мой комментарий|Заказать запасные части для швейной машинки в этой лавке.
What time does the swimming pool open?|Спортивный центр|Мой комментарий|Уточнить время открытия бассейна по будням."""

NEGATIVES = (
    "Как реставрируют фрески в соборах?",
    "Расписание запуска космических ракет",
    "Где добывают натуральный янтарь?",
    "Как расшифровать азбуку Морзе?",
    "Кто изобрёл шариковую ручку?",
    "How does a volcanic eruption start?",
    "How many bones are in a human hand?",
    "History of the Roman senate",
    "Which languages are spoken in Peru?",
    "How are diamonds graded for clarity?",
)

DISTRACTORS = (
    ("Сад на склоне", "Весна", "План посадки яблонь на южном склоне сада."),
    (
        "Сбор дождевой воды",
        "Анализ",
        "Анализ проб дождевой воды помогает оценить загрязнение воздуха.",
    ),
    (
        "Велосипед в городе",
        "Настройка",
        "Высота велосипедного седла зависит от длины ног.",
    ),
    (
        "Городские маршруты",
        "Набережная",
        "Вечерние экскурсии по реке на моторных лодках.",
    ),
    (
        "Речная экспедиция",
        "Измерения",
        "Скорость течения реки определяли по времени движения поплавка.",
    ),
    ("Полевой журнал", "Исследования", "Глубину озера зимой определяют через прорубь."),
    (
        "Cycling to work",
        "Travel",
        "Leave your bike in the bicycle parking area by the train station.",
    ),
    (
        "Kitchen trials",
        "Temperature",
        "A refrigerator thermometer helps monitor milk storage conditions.",
    ),
    (
        "Energy use",
        "Tests",
        "Compare the electricity used by two ovens baking the same loaf.",
    ),
    (
        "Vacuum flasks",
        "Outdoor meals",
        "Keep ice cream frozen on the way home by packing it in a cold bag.",
    ),
    ("Music club", "Shop", "Ukulele strings are sold in sets of four."),
    (
        "Short films",
        "Projection",
        "A cinema projector needs a dark room and a flat screen.",
    ),
)


def build(vault: Path) -> list[Case]:
    cases = []

    def write(title: str, section: str, quote: str, intro: str = "") -> Target:
        uid = uuid5(NAMESPACE_URL, "sb4/" + title + "/" + section)
        url = f"https://collection.invalid/read/{uid.hex[:10]}?edition=2&lang=original"
        bookmark = section == "Мой комментарий"
        kind = "bookmark" if bookmark else "article"
        (vault / f"{uid}.md").write_text(
            f"---\nid: {uid}\ntype: {kind}\ntitle: {title}\nurl: {url}\n---\n"
            f"{intro}## {section}\n\n{quote}\n"
        )
        return Target(uid, url, section, quote)

    for group, rows, columns in (
        ("ru_ru", RU_RU, "День | Осадки, мм | Испарение, мм | Влажность, %"),
        ("ru_en", RU_EN, "Day | Temperature, C | Power, W | Humidity, %"),
        ("en_ru", EN_RU, "День | Уровень, см | Температура, C | Прозрачность, см"),
    ):
        for index, row in enumerate(rows.splitlines()):
            query, title, section, quote = row.split("|")
            intro = ""
            if index == 0:
                header = "Observations" if group == "ru_en" else "Наблюдения"
                intro = f"## {header}\n\n| {columns} |\n|---|---|---|---|\n"
                intro += (
                    "".join(
                        f"| {i} | {i % 19} | {i % 11} | {40 + i % 27} |\n"
                        for i in range(1, 241)
                    )
                    + "\n"
                )
            cases.append(Case(group, query, write(title, section, quote, intro)))
    for title, section, quote in DISTRACTORS:
        write(title, section, quote)
    cases.extend(Case("empty", query, None) for query in NEGATIVES)
    return cases
