from pathlib import Path

ARTICLES = Path("02 Материалы/Статьи")
IMAGES = Path("08 Вложения/Изображения")
NOTES = Path("01 Заметки")
TASKS = Path("04 Задачи")

TELEGRAM = Path("02 Материалы/Telegram")
TELEGRAM_FILES = Path("08 Вложения/Telegram")


def source_folder(kind: str) -> Path:
    return {
        "telegram": TELEGRAM,
        "github": Path("02 Материалы/GitHub"),
        "youtube": Path("02 Материалы/Видео"),
        "paper": Path("02 Материалы/Исследования"),
    }.get(kind, ARTICLES)
