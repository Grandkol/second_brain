"""Conservative local mention proposals with literal evidence in the material."""

import re
from collections.abc import Iterator

from second_brain.vocabulary import matches, normalized

KINDS = {
    "sb_people": "Человек",
    "sb_organizations": "Организация",
    "sb_technologies": "Технология",
    "sb_products": "Продукт",
    "sb_projects": "Проект",
    "sb_works": "Произведение",
    "sb_places": "Место",
}
CUES = {
    "sb_people": "автор|человек|докладчик|редактор|коллега|person|author|speaker|by",
    "sb_organizations": "организация|компания|фонд|студия|ооо|organization|company|studio",
    "sb_technologies": "технология|язык|фреймворк|протокол|technology|language|framework",
    "sb_products": "продукт|приложение|инструмент|product|tool|app",
    "sb_projects": "проект|репозиторий|project|repository",
    "sb_works": "книг[ау]|курс|course|фильм|роман|произведение|картин[аы]|book|film|novel|movie|work",
    "sb_places": "город|страна|место|регион|city|country|place|region",
}
WORD = r"[A-ZА-ЯЁ.][\w+#-]*(?:\.[\w+#-]+)*"
NAME = rf"{WORD}(?: {WORD}){{0,3}}"
TECH_NAME = rf"[a-z][\w+#-]*(?:\.[\w+#-]+)*|{NAME}"
PATTERNS = {
    key: re.compile(
        rf'\b(?i:{cue})\b(?: *[:—-] *| +)(?:[«“"]([^»”"]{{1,80}})[»”"]|({TECH_NAME if key == "sb_technologies" else NAME}))'
    )
    for key, cue in CUES.items()
}


def grounded(material: str, value: str) -> bool:
    return 0 < len(value) <= 80 and matches(normalized(material), value)


def proposals(material: str) -> Iterator[tuple[str, str, str]]:
    for key, pattern in PATTERNS.items():
        for match in pattern.finditer(material):
            value = (match[1] or match[2]).strip()
            if value and value != "." and len(value) <= 80:
                yield key, value, f"В тексте «{match[0]}»"
