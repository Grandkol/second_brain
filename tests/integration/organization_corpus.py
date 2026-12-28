"""Frozen synthetic holdout for stage 5, section 5.3. Never use for tuning.

Use this approved dictionary, no personal rules or aliases. Submit ordinary
notes unless kind says otherwise. Seed no labels. Required and optional
values together define the entire allowed set, separately for each field.
A review or skip case permits no automatic additions of any kind.
"""

from typing import NamedTuple

BACKEND = "Разработка/Backend"
AGENTS = "Искусственный интеллект/AI-агенты"

CATEGORIES = (
    "Разработка",
    BACKEND,
    "Искусственный интеллект",
    AGENTS,
    "Обучение",
    "Обучение/Практика",
    "Работа и бизнес",
    "Работа и бизнес/Практика",
    "Финансы",
    "Здоровье",
    "Личное",
    "Идеи",
)
TAGS = (
    "Python",
    "FastAPI",
    "PostgreSQL",
    "Docker",
    "TypeScript",
    "тестирование",
    "бюджет",
    "йога",
)


class Case(NamedTuple):
    text: str
    categories: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    optional_categories: tuple[str, ...] = ()
    optional_tags: tuple[str, ...] = ()
    kind: str = "note"
    private: bool = False


CLEAR = (
    Case(
        "Backend на FastAPI для выдачи билетов",
        (BACKEND,),
        ("FastAPI",),
        optional_tags=("Python",),
    ),
    Case("An async backend in Python", (BACKEND,), ("Python",)),
    Case("Очередь в PostgreSQL для модуля Backend.", (BACKEND,), ("PostgreSQL",)),
    Case("Backend в Docker с отдельной сетью", (BACKEND,), ("Docker",), private=True),
    Case(
        "Что изменилось в Python при чтении таблиц?",
        tags=("Python",),
        optional_categories=(BACKEND, "Разработка"),
    ),
    Case(
        "FastAPI dependency overrides in unit tests",
        tags=("FastAPI",),
        optional_tags=("Python",),
        optional_categories=(BACKEND, "Разработка"),
    ),
    Case(
        "План миграции индексов в PostgreSQL",
        tags=("PostgreSQL",),
        optional_categories=(BACKEND, "Разработка"),
    ),
    Case(
        "A minimal Docker image for a command-line utility",
        tags=("Docker",),
        optional_categories=(BACKEND, "Разработка"),
    ),
    Case(
        "Типы событий в TypeScript",
        tags=("TypeScript",),
        optional_categories=("Разработка",),
    ),
    Case(
        "Регрессионное тестирование страниц каталога",
        tags=("тестирование",),
        optional_categories=("Разработка",),
    ),
    Case("Финансы семьи и бюджет на лето", ("Финансы",), ("бюджет",), private=True),
    Case("Здоровье спины и йога для начинающих", ("Здоровье",), ("йога",)),
    Case("Обучение детей игре на флейте", ("Обучение",)),
    Case("Работа и бизнес в малом городе", ("Работа и бизнес",)),
    Case("Искусственный интеллект в музыкальной школе", ("Искусственный интеллект",)),
    Case("AI-агенты для разбора переписки", (AGENTS,)),
    Case("Разработка интерфейса кассы на TypeScript", ("Разработка",), ("TypeScript",)),
    Case("Личное — впечатления от переезда", ("Личное",), private=True),
    Case("Идеи для короткого документального фильма", ("Идеи",)),
    Case("Финансы и здоровье — темы двух лекций", ("Финансы", "Здоровье")),
    Case(
        "Python and PostgreSQL for survey analysis",
        tags=("Python", "PostgreSQL"),
        optional_categories=(BACKEND, "Разработка"),
    ),
    Case(
        "Тестирование API на Python в Docker",
        tags=("тестирование", "Python", "Docker"),
        optional_categories=(BACKEND, "Разработка"),
    ),
    Case(
        "Backend prototype with Python and FastAPI", (BACKEND,), ("Python", "FastAPI")
    ),
    Case("Обучение и разработка учебных пособий", ("Обучение", "Разработка")),
)

REVIEW = (
    Case("Практика по вторникам в павильоне"),
    Case("Новая практика в мастерской", private=True),
    Case("Как проходит практика за рубежом?"),
    Case("Посмотреть описание #керамика"),
    Case("Мастерская #фотография приглашает гостей"),
    Case("Курс #ландшафт по городским садам"),
    Case("Rendering benchmarks for #PyTorch"),
    Case("Concurrency notes for #FastAPIClient"),
    Case("Материалы клуба #йогатерапия"),
    Case("История проекта #DockerfileLint"),
)

SKIP = (
    Case("Купить молоко и хлеб", kind="task"),
    Case("Забрать ключи у соседа", kind="task", private=True),
    Case("Купить кружку с надписью Python", kind="task"),
    Case("Сверить бюджет за неделю", kind="digest"),
    Case("Backend в Docker", kind="summary"),
    Case("Python и FastAPI", kind="summary", private=True),
)
