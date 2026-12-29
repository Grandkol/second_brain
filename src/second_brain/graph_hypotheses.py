"""Local comparisons of two explicit, dated statements in owner notes."""

import re
from collections.abc import Iterator
from datetime import date
from hashlib import sha256
from itertools import combinations
from typing import Any, NamedTuple
from uuid import UUID

from second_brain import graph, graph_review, graph_write
from second_brain.graph_chat import title
from second_brain.knowledge_chat import STALE, View
from second_brain.preferences import read_preferences
from second_brain.search_documents import Document, Snapshot, prose_lines
from second_brain.source_matches import address
from second_brain.task_versions import Connection, TaskSession

PREFIX = r"(?:(\d{4}-\d{2}-\d{2}) )?Для ([\w -]{1,60}?) "
CHOICE = re.compile(
    PREFIX + r"(рассматривал[аи]?|выбрал[аи]?|заменил[аи]? ([\w+-]+) на) ([\w+-]+)\.?",
    re.IGNORECASE,
)
SUPPORT = re.compile(
    PREFIX + r"([\w-]+) (не )?поддерживает ([\w+-]+)\.?", re.IGNORECASE
)
PORT = re.compile(
    PREFIX + r"(основной порт [\w-]+) [—–-] ([1-9][0-9]{0,4})\.?", re.IGNORECASE
)


class Area(NamedTuple):
    project: UUID | None
    assigned: tuple[UUID, ...]
    people: tuple[str, ...]
    projects: tuple[str, ...]


def area(doc: Document, links: graph.Graph, snapshot: Snapshot) -> Area | None:
    related = [
        (key, e.kind)
        for key, edges in links.get(doc.id, {}).items()
        for e in edges
        if e.source == doc.id and e.kind in ("project", "mention")
    ]
    if any(snapshot.documents[key].private != doc.private for key, _ in related):
        return None
    projects = {key for key, kind in related if kind == "project"}
    for field in ("projects", "project_ids"):
        values = doc.fields.get(field, [])
        if not isinstance(values, list) or len(values) > 1 or (values and not projects):
            return None
    if len(projects) > 1:
        return None
    assigned = tuple(sorted({key for key, kind in related if kind == "mention"}))
    mentions = []
    for field in ("sb_people", "sb_projects"):
        values = doc.fields.get(field, [])
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            return None
        mentions.append(tuple(sorted(graph.canonical(v) for v in values)))
    return Area(next(iter(projects), None), assigned, mentions[0], mentions[1])


class Fact(NamedTuple):
    doc: Document
    quote: str
    event: date | None
    context: str
    subject: str
    role: str
    value: str
    previous: str
    area: Area

    def display(self, zone: str) -> str:
        saved = self.doc.saved(zone)
        when = f"Событие {self.event:%d.%m.%Y}\n" if self.event else ""
        if saved:
            when += f"Запись {saved:%d.%m.%Y}\n"
        return f"{self.role} · {title(self.doc)}\n{when}«{self.quote}»"


def facts(doc: Document, context_area: Area) -> Iterator[Fact]:
    for _, quote in prose_lines(doc.body):
        line = " ".join(quote.replace("**", "").split())
        if len(quote) > 250:
            continue
        if match := CHOICE.fullmatch(line):
            day, context, verb, previous, value = match.groups()
            subject = "выбор"
            role = "Вариант" if verb.lower().startswith("рассматривал") else "Решение"
        elif match := SUPPORT.fullmatch(line):
            day, context, actor, negative, feature = match.groups()
            subject = f"{actor} поддерживает {feature}"
            role = "Отрицание" if negative else "Утверждение"
            value = "no" if negative else "yes"
            previous = ""
        elif match := PORT.fullmatch(line):
            day, context, subject, value = match.groups()
            if int(value) > 65535:
                continue
            previous = ""
            role = "Значение"
        else:
            continue
        try:
            event = date.fromisoformat(day) if day else None
        except ValueError:
            continue
        yield Fact(
            doc,
            quote,
            event,
            graph.canonical(context),
            graph.canonical(subject),
            role,
            graph.canonical(value),
            graph.canonical(previous or ""),
            context_area,
        )


class Hypothesis(NamedTuple):
    first: Fact
    last: Fact
    kind: str
    reason: str

    revised: bool = False
    lowered: bool = False

    @property
    def condition(self) -> str:
        key = self.first.context, self.first.subject, self.first.area, self.kind
        return sha256(repr(key).encode()).hexdigest()

    @property
    def key(self) -> tuple[UUID, UUID, str]:
        return self.last.doc.id, self.first.doc.id, self.kind

    @property
    def fingerprint(self) -> str:
        # Keep paths, titles, Markdown style and unrelated prose out of a refusal.
        return sha256(
            repr((self.key, self.first[2:], self.last[2:])).encode()
        ).hexdigest()

    @property
    def choice(self) -> graph_write.Choice:
        return graph_write.Choice(
            self.last.doc, self.first.doc, self.kind, "comparison", self.reason
        )


def compare(group: list[Fact]) -> Iterator[Hypothesis]:
    if group[0].subject != "выбор":
        for first, last in combinations(sorted(group, key=lambda f: f.doc.id), 2):
            if (
                first.doc.id != last.doc.id
                and first.event
                and first.event == last.event
                and first.value != last.value
            ):
                yield Hypothesis(
                    first,
                    last,
                    "contradicts",
                    "Возможное противоречие · разные значения на одну дату",
                )
        return
    for choice in group:
        if choice.role != "Решение":
            continue
        if choice.previous:
            prior = [
                f
                for f in group
                if f.role == "Решение"
                and f.value == choice.previous
                and f.doc.id != choice.doc.id
                and f.event
                and choice.event
                and f.event < choice.event
            ]
            if len(prior) == 1 and choice.value != choice.previous:
                yield Hypothesis(
                    prior[0], choice, "replaces", "Явная замена прежнего выбора"
                )
        else:
            for option in group:
                if option.role != "Вариант" or choice.doc.id == option.doc.id:
                    continue
                if option.event and choice.event:
                    if option.event < choice.event:
                        yield Hypothesis(option, choice, "continues", "Ход выбора")
                else:
                    yield Hypothesis(
                        option,
                        choice,
                        "continues",
                        "Вариант и решение · порядок событий неизвестен",
                    )


class Rule(NamedTuple):
    examples: tuple[Hypothesis, Hypothesis]
    active: bool

    @property
    def condition(self) -> str:
        return self.examples[0].condition


def independent(a: Hypothesis, b: Hypothesis) -> bool:
    sources: set[UUID | str] = set()
    for fact in (a.first, a.last, b.first, b.last):
        doc = fact.doc
        keys: set[UUID | str] = {doc.id, *doc.sources, repr(fact[2:])}
        if doc.url:
            keys.add(address(doc.url))
        if isinstance(publications := doc.fields.get("publication_ids"), list):
            keys.update(str(post) for post in publications if post)
        if sources.intersection(keys):
            return False
        sources.update(keys)
    return True


def review(
    db: Connection, session: TaskSession, snapshot: Snapshot, private: bool
) -> tuple[list[Hypothesis], list[Rule]]:
    scope = graph_write.scope(session)
    blocked = set(
        db.execute(
            "SELECT source,target,kind FROM graph_exclusions WHERE bot_id=%s AND owner_id=%s AND vault=%s",
            scope,
        )
    )
    declined: dict[tuple[UUID, UUID, str], set[str]] = {}
    corrected = set()
    for source, target, kind, signature, decision in db.execute(
        "SELECT source,target,kind,facts,decision FROM graph_feedback WHERE bot_id=%s AND owner_id=%s AND vault=%s AND private=%s",
        (*scope, private),
    ):
        declined.setdefault((source, target, kind), set()).add(signature)
        if decision == "different":
            corrected.add(signature)
    states: dict[str, str] = dict(
        db.execute(
            "SELECT condition,state FROM graph_comparison_rules WHERE bot_id=%s AND owner_id=%s AND vault=%s AND private=%s",
            (*scope, private),
        )
    )
    groups: dict[tuple[str, str, Area, date | None], list[Fact]] = {}
    links = graph.relations(db, session, snapshot, private)
    for doc in snapshot.documents.values():
        if doc.kind != "note" or doc.private != private:
            continue
        if context_area := area(doc, links, snapshot):
            for fact in facts(doc, context_area):
                day = None if fact.subject == "выбор" else fact.event
                groups.setdefault(
                    (fact.context, fact.subject, context_area, day), []
                ).append(fact)
    examples: dict[str, list[Hypothesis]] = {}
    open_pairs: dict[str, Hypothesis] = {}
    for group in groups.values():
        for pair in compare(group):
            source, target, kind = pair.key
            if pair.key in blocked or (
                kind == "contradicts" and (target, source, kind) in blocked
            ):
                continue
            edges = links.get(source, {}).get(target, [])
            if any(
                e.kind == kind and (e.source == source or kind == "contradicts")
                for e in edges
            ):
                continue
            if pair.fingerprint in corrected:
                examples.setdefault(pair.condition, []).append(pair)
            elif pair.fingerprint not in declined.get(pair.key, set()):
                open_pairs[pair.fingerprint] = pair._replace(
                    revised=pair.key in declined
                )

    rules = []
    hidden = set()
    for condition, matches in examples.items():
        state = states.get(condition)
        if state in ("rejected", "disabled"):
            continue
        for a, b in combinations(matches, 2):
            if independent(a, b):
                rules.append(Rule((a, b), state == "active"))
                if state == "active":
                    hidden.add(condition)
                break
    pairs = [
        p._replace(lowered=p.condition in examples)
        for p in open_pairs.values()
        if p.condition not in hidden
    ]
    pairs.sort(key=lambda p: (p.lowered, p.first.event or date.min, p.key))
    return pairs, rules


def listing(
    db: Connection,
    session: TaskSession,
    pairs: list[Hypothesis],
    rules: list[Rule],
    snapshot: Snapshot,
    index: int,
) -> View:
    view = View("Нет гипотез.")
    if pairs:
        pair = pairs[index % len(pairs)]
        zone = read_preferences(db, *session[2:], "Europe/Moscow").zone
        view.text = (
            f"Гипотеза · {pair.reason}\n{graph_review.describe(pair.choice)}\n\n"
            + pair.first.display(zone)
            + "\n\n"
            + pair.last.display(zone)
        )
        if pair.revised:
            view.text += (
                "\n\nИзменилось основание после отказа. Сверьте факты и контекст."
            )
        if pair.lowered:
            view.text += "\nПоказано ниже из-за похожего исправления."
        common = graph_review.context(db, session, pair.first.doc, pair.last.doc)
        for label, decision in (
            ("Принять", "accept"),
            ("Исправить", "correct"),
            ("Отклонить", "reject"),
            ("Не предлагать", "block"),
        ):
            view.button(
                db, session, label, "hyp_" + decision, facts=pair.fingerprint, **common
            )
    if rules:
        rule = rules[index % len(rules)]
        fact = rule.examples[0].first
        scope = "приватные" if fact.doc.private else "обычные"
        view.text += f"\n\nПравило · {scope} заметки для {fact.context}\nСкрывать «{graph.LABELS[rule.examples[0].kind][0]}» для «{fact.subject}». В обоих примерах отмечены разные контексты."
        docs = [
            snapshot.documents[key]
            for key in (fact.area.project, *fact.area.assigned)
            if key
        ]
        if docs:
            view.text += "\nТолько с теми же связями · " + ", ".join(
                title(d) for d in docs
            )
        if names := fact.area.people + fact.area.projects:
            view.text += "\nУпоминания · " + ", ".join(names)
        for example in rule.examples:
            docs.extend((example.first.doc, example.last.doc))
            label = f"{example.first.event:%d.%m.%Y} · " if example.first.event else ""
            view.text += (
                f"\n{label}{title(example.first.doc)} и {title(example.last.doc)}"
            )
        options = (
            [("Отключить правило", "disabled")]
            if rule.active
            else [("Принять правило", "active"), ("Отклонить правило", "rejected")]
        )
        for label, state in options:
            view.button(
                db,
                session,
                label,
                "hyp_rule",
                condition=rule.condition,
                state=state,
                **graph_review.context(db, session, *docs),
            )
    if len(pairs) > 1 or len(rules) > 1:
        view.button(
            db,
            session,
            "Далее",
            "hyp_list",
            index=index + 1,
            **graph_review.context(db, session),
        )
    return view


def action(
    db: Connection,
    session: TaskSession,
    snapshot: Snapshot,
    command: str,
    payload: dict[str, Any],
) -> View:
    private = payload["mode"]
    pairs, rules = review(db, session, snapshot, private)
    scope = (*graph_write.scope(session), private)
    if command == "hyp_list":
        view = listing(db, session, pairs, rules, snapshot, payload.get("index", 0))
        if private:
            view.text = "🔒 " + view.text
        return view
    if command == "hyp_rule":
        state = payload["state"]
        if not any(
            r.condition == payload["condition"] and r.active == (state == "disabled")
            for r in rules
        ):
            return View(STALE)
        db.execute(
            """INSERT INTO graph_comparison_rules VALUES (%s,%s,%s,%s,%s,%s)
            ON CONFLICT(bot_id,owner_id,vault,private,condition) DO UPDATE SET state=excluded.state,updated=now()""",
            (*scope, payload["condition"], state),
        )
        return View(
            {
                "active": "Правило включено.",
                "disabled": "Правило отключено.",
                "rejected": "Правило отклонено.",
            }[state]
        )
    current = next((p for p in pairs if p.fingerprint == payload["facts"]), None)
    if not current:
        return View(STALE)
    if command == "hyp_block":
        graph_write.block(db, session, current.choice, "forbidden")
        return View("Повторное предложение этой связи запрещено.")
    if command == "hyp_correct":
        view = View(
            graph_review.describe(current.choice)
            + "\nУточните контекст. Если записи относятся к разным ситуациям, отметьте это."
        )
        view.button(db, session, "Разные контексты", "hyp_different", **payload)
        return view
    if command in ("hyp_reject", "hyp_different"):
        db.execute(
            "INSERT INTO graph_feedback VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (*scope, *current.key, current.fingerprint, command.removeprefix("hyp_")),
        )
        if command == "hyp_different":
            return View(
                "Отмечены разные контексты. Похожие предложения появятся ниже в очереди."
            )
        return View("Отклонено до изменения факта или контекста.")
    graph_write.apply(db, session, current.choice, manual=True)
    if current.kind == "contradicts":
        return View(
            "Связь сохранена. Разногласие отмечено. Какая запись истинна, решать вам."
        )
    return View("Связь сохранена. " + graph_review.describe(current.choice))
