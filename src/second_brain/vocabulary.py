"""Owner-approved tag spellings shared by classification and local search."""

import re
from collections import defaultdict


def normalized(value: str) -> str:
    return " ".join(value.casefold().split())


def matches(body: str, value: str) -> bool:
    return bool(
        re.search(r"(?<![\w.+])" + re.escape(normalized(value)) + r"(?![\w+#])", body)
    )


class Tags:
    def __init__(self, names: list[str], synonyms: dict[str, list[str]]) -> None:
        self.spellings = {name: [name, *synonyms.get(name, [])] for name in names}
        self.by_term: dict[str, list[str]] = defaultdict(list)
        for name, forms in self.spellings.items():
            for value in forms:
                choices = self.by_term[normalized(value)]
                if name not in choices:
                    choices.append(name)

    def options(self, value: str) -> list[str]:
        return self.by_term.get(normalized(value), [])

    def variants(self, value: str) -> list[str]:
        names = self.options(value)
        if len(names) != 1:
            return [value]
        return [v for v in self.spellings[names[0]] if len(self.options(v)) == 1]

    def excluded(self, values: list[str]) -> set[str]:
        result = set(map(normalized, values))
        for value in values:
            for name in self.options(value):
                result.update(map(normalized, self.spellings[name]))
        return result
