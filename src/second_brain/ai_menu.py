import re
from datetime import date
from decimal import Decimal
from hashlib import sha256
from typing import NamedTuple
from uuid import UUID

import psycopg
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from psycopg.types.json import Jsonb

from second_brain import knowledge_ai, material_policy
from second_brain.ai import (
    AI,
    CHAT_KINDS,
    KINDS,
    STATES,
    BudgetWarning,
    dollars,
    revoke_ai,
)
from second_brain.comparison import comparison, stop_examples


class AIPage(NamedTuple):
    text: str
    markup: InlineKeyboardMarkup | None = None
    warning: BudgetWarning | None = None


def ai_menu(ai: AI, command: str, message: int) -> AIPage:
    buttons: list[list[InlineKeyboardButton]] = []

    def button(label: str, data: str) -> None:
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"ai:{data}")])

    def page(text: str, warning: BudgetWarning | None = None) -> AIPage:
        return AIPage(text, InlineKeyboardMarkup(inline_keyboard=buttons), warning)

    models = ai.provider.models if ai.provider else ()
    choices = {sha256(m.name.encode()).hexdigest()[:16]: m for m in models}
    action = command.removeprefix("ai:")
    if action in ("compare:stop", "compare:live"):
        button("Назад", "compare")
        if action == "compare:stop":
            return page(stop_examples())
        return page(
            "Платный запуск не разрешён. Предлагаемые $1 входят в $15 за месяц. Отдельно согласуйте доступ, маркировку, модели, тарифы, примеры, пороги и сумму пробы."
        )
    if action == "compare":
        button("Проверить остановку", "compare:stop")
        button("Условия реальной пробы", "compare:live")
        button("Назад", "models")
        return page(comparison())
    if settle := re.fullmatch(
        r"/ai (сверка|перерасход) ([0-9a-f]{32}) (\d{1,15}(?:[.,]\d{1,15})?)", action
    ):
        status = ai.reconcile(
            UUID(settle[2]),
            Decimal(settle[3].replace(",", ".")),
            confirm=settle[1] == "перерасход",
        )
        if status == "overrun":
            return AIPage(
                f"Сумма превышает оценку. Платные запросы остановлены. Сверьте расход и подтвердите отдельной командой\n/ai перерасход {settle[2]} {settle[3]}"
            )
        if status == "mismatch":
            return AIPage("Проверьте сумму и команду в очереди. Списание не сверено.")
        if status == "settled":
            return AIPage("Расход сверён.")
        return AIPage("Нет открытого списания для сверки.")
    if period := re.fullmatch(r"/budget ([1-9]\d{3}-(?:0[1-9]|1[0-2]))", action):
        report, warning = ai.budget(date.fromisoformat(period[1] + "-01"))
        return AIPage(report, warning=warning)
    with psycopg.connect(ai.session.database) as db:
        state = ai.lock(db)
        if internet := re.fullmatch(r"/ai интернет (вкл|выкл)", command):
            db.execute(
                """UPDATE ai_accounts SET last_command=%s,web=%s,revision=revision+1
                WHERE bot_id=%s AND owner_id=%s AND test=%s AND last_command<%s""",
                (message, internet[1] == "вкл", *ai.owner, message),
            )
            state = ai.lock(db)
            action = "web"
        if action == "web":
            button("AI", "home")
            return page(
                f"Веб-поиск {'включён' if state.web else 'выключен'}. Каждая проверка требует прямой просьбы и разрешения чата. Поиску передаётся только публичная фраза.\nВключить · /ai интернет вкл\nВыключить · /ai интернет выкл"
            )
        if toggle := re.fullmatch(r"/ai чат (вкл|выкл)", command):
            db.execute(
                """UPDATE ai_accounts SET last_command=%s,chat=%s,chat_epoch=chat_epoch+1,revision=revision+1
                WHERE bot_id=%s AND owner_id=%s AND test=%s AND last_command<%s""",
                (message, toggle[1] == "вкл", *ai.owner, message),
            )
            state = ai.lock(db)
            action = "chat"
        if action == "chat":
            button("AI", "home")
            return page(
                f"Внешний чат {'включён' if state.chat else 'выключен'}. Обычный вопрос и разрешённые фрагменты могут передаваться в OpenAI. Для закрытого вопроса используйте /save_private.\nВключить · /ai чат вкл\nВыключить · /ai чат выкл"
            )
        if switch := re.fullmatch(r"/ai разметка (вкл|выкл)", command):
            db.execute(
                """UPDATE ai_accounts SET last_command=%s,classify=%s,revision=revision+1
                WHERE bot_id=%s AND owner_id=%s AND test=%s AND last_command<%s""",
                (message, switch[1] == "вкл", *ai.owner, message),
            )
            previous = state
            state = ai.lock(db)
            if state.classify and not previous.classify:
                knowledge_ai.baseline(db, ai)
            action = "knowledge"
        if action == "knowledge":
            button("Расходы", "budget")
            button("AI", "home")
            return page(
                f"Внешняя классификация {'включена' if state.classify else 'выключена'} · до {dollars(state.knowledge_limit, exact=True)} внутри общего лимита.\n"
                "После принятия словаря новые сложные материалы могут передаваться фрагментами в OpenAI. Ответы попадут в /review.\n"
                "Включить · /ai разметка вкл\nВыключить · /ai разметка выкл\nИзменить предел · /budget разметка 3"
            )
        if change := re.fullmatch(
            r"/(budget|budget разметка|ai порог) (\d{1,5}(?:[.,]\d{1,6})?)", command
        ):
            amount = Decimal(change[2].replace(",", "."))
            db.execute(
                """UPDATE ai_accounts SET last_command=%s,monthly=%s,threshold=%s,knowledge_limit=%s,revision=revision+1
                WHERE bot_id=%s AND owner_id=%s AND test=%s AND last_command<%s""",
                (
                    message,
                    amount if change[1] == "budget" else state.monthly,
                    amount if change[1] == "ai порог" else state.threshold,
                    amount if change[1] == "budget разметка" else state.knowledge_limit,
                    *ai.owner,
                    message,
                ),
            )
            previous = state
            state = ai.lock(db)
            if state.classify and (
                state.monthly > previous.monthly
                or state.knowledge_limit > previous.knowledge_limit
            ):
                knowledge_ai.baseline(db, ai)
            db.execute(
                """UPDATE ai_months SET monthly=%s,knowledge_limit=%s WHERE bot_id=%s AND owner_id=%s AND test=%s AND period=%s""",
                (
                    state.monthly,
                    state.knowledge_limit,
                    *ai.owner,
                    ai.today(db).replace(day=1),
                ),
            )
            action = "/budget" if change[1].startswith("budget") else "home"
        if action in ("budget", "/budget"):
            db.commit()
            button("AI", "home")
            report, warning = ai.budget()
            return page(report + "\nИзменить лимит · /budget 15", warning)
        if action == "models":
            labels = []
            for kind, (label, level) in KINDS.items():
                if ai.retired(kind) or kind in CHAT_KINDS:
                    continue
                model = ai.model(state, kind)
                labels.append(
                    f"{label} · {model.level} · {model.name}"
                    if model
                    else f"{label} · {level} · недоступно"
                )
                button(label, f"pick:{kind}")
            button("Сравнить на примерах", "compare")
            button("AI", "home")
            return page("\n".join(labels))
        if (
            action.startswith("pick:")
            and action[5:] in KINDS
            and action[5:] not in CHAT_KINDS
            and not ai.retired(action[5:])
        ):
            for token, m in choices.items():
                button(
                    f"{m.level} · {m.name}",
                    f"set:{state.revision}:{action[5:]}:{token}",
                )
            button("Назад", "models")
            return page("Выберите модель" if models else "Нет разрешённых моделей.")
        if update := re.fullmatch(
            r"(pause|resume|off|on|set):(\d+)(?::([a-z]+):([0-9a-f]{16}))?", action
        ):
            choice = update[1]
            if int(update[2]) != state.revision:
                button("AI", "home")
                return page("Настройки изменились. Откройте меню заново.")
            if choice == "set":
                if (
                    update[3] not in KINDS
                    or update[3] in CHAT_KINDS
                    or ai.retired(update[3])
                    or update[4] not in choices
                ):
                    return AIPage("Модель недоступна.")
                state.selected[update[3]] = choices[update[4]].name
            db.execute(
                """UPDATE ai_accounts SET revision=revision+1,enabled=%s,paused=%s,selected=%s,
                failure=CASE WHEN %s AND failure='key' THEN '' ELSE failure END
                WHERE bot_id=%s AND owner_id=%s AND test=%s""",
                (
                    choice == "on" or (state.enabled and choice != "off"),
                    choice == "pause" or (state.paused and choice != "resume"),
                    Jsonb(state.selected),
                    choice == "on" and not state.enabled,
                    *ai.owner,
                ),
            )
            if choice in ("resume", "on") and state.classify:
                knowledge_ai.baseline(db, ai)
            if choice == "off":
                revoke_ai(db, *ai.owner)
                db.execute(
                    "UPDATE ai_accounts SET chat_epoch=chat_epoch+1 WHERE bot_id=%s AND owner_id=%s AND test=%s",
                    ai.owner,
                )
            state = ai.lock(db)
        if grant := re.fullmatch(r"approve:([0-9a-f]{32}):(\d+)", action):
            if state.revision != int(grant[2]) or not ai.connected(state):
                return AIPage("Настройки изменились. Нужна новая оценка.")
            accepted = db.execute(
                """UPDATE ai_jobs SET state='approved' WHERE bot_id=%s AND owner_id=%s AND test=%s
                AND job=%s AND state='approval' AND revision=%s""",
                (*ai.owner, UUID(grant[1]), state.revision),
            ).rowcount
            return AIPage(
                "Доплата разрешена. Продолжите исходное задание."
                if accepted
                else "Оценка устарела."
            )
        if cancel := re.fullmatch(r"cancel:([0-9a-f]{32})", action):
            stopped = db.execute(
                """UPDATE ai_jobs SET state='cancelled',blocked=NULL WHERE bot_id=%s AND owner_id=%s AND test=%s
                AND job=%s AND state IN ('waiting','approval','approved')""",
                (*ai.owner, UUID(cancel[1])),
            ).rowcount
            return AIPage("Задание отменено." if stopped else "Действие устарело.")
        if retry := re.fullmatch(r"retry:([0-9a-f]{32}):(\d{1,9})", action):
            resumed = (
                ai.connected(state)
                and db.execute(
                    """UPDATE ai_jobs SET state='waiting',resumes=resumes+1,fingerprint=''
                WHERE bot_id=%s AND owner_id=%s AND test=%s AND job=%s AND resumes=%s
                AND priority>=2 AND kind<>'knowledge' AND state IN ('temporary','key')""",
                    (*ai.owner, UUID(retry[1]), int(retry[2])),
                ).rowcount
            )
            return AIPage(
                "Задание снова в очереди."
                if resumed
                else "Проверьте доступ и состояние задания."
            )
        if browse := re.fullmatch(r"queue(?::(\d{1,8}))?", action):
            offset = int(browse[1] or "0")
            ai.ready_job(db, state, sum(ai.totals(db, ai.today(db)), Decimal(0)))
            jobs = db.execute(
                """SELECT kind,state,job,quote,revision,priority,resumes,blocked FROM ai_jobs WHERE bot_id=%s AND owner_id=%s AND test=%s
                ORDER BY (state IN ('review','approval','waiting','approved')) DESC,position DESC LIMIT 16 OFFSET %s""",
                (*ai.owner, offset),
            ).fetchall()
            if material_policy.SOURCE_SUMMARIES:
                buttons.append(
                    [InlineKeyboardButton(text="Конспекты", callback_data="sm:queue")]
                )
            pending = db.execute(
                """SELECT prompt FROM telegram_captures WHERE bot_id=%s AND chat_id=%s
                AND progress_id=0 AND prompt IS NOT NULL AND plan IS NULL ORDER BY message_id LIMIT 1""",
                ai.owner[:2],
            ).fetchone()
            if pending:
                buttons.append(
                    [
                        InlineKeyboardButton(
                            text="Повторить вопрос",
                            callback_data=f"reopen:{pending[0].hex}",
                        )
                    ]
                )
            if offset:
                button("Назад", f"queue:{max(0, offset - 15)}")
            if len(jobs) > 15:
                button("Далее", f"queue:{offset + 15}")
                jobs = jobs[:15]
            for kind, status, job, quote, revision, priority, resumes, _ in jobs:
                if (
                    priority >= 2
                    and kind != "knowledge"
                    and status in ("temporary", "key")
                    and ai.connected(state)
                ):
                    button(f"Возобновить · {job.hex[:8]}", f"retry:{job.hex}:{resumes}")
                if status in ("waiting", "approval", "approved"):
                    button(f"Отменить · {job.hex[:8]}", f"cancel:{job.hex}")
                if status == "approval":
                    button(
                        f"Доплатить до {dollars(quote, exact=True)}",
                        f"approve:{job.hex}:{revision}",
                    )
            button("AI", "home")
            return page(
                "\n".join(
                    [
                        "Очередь AI",
                        *(
                            f"{job.hex[:8]} · {KINDS[k][0]} · {STATES[blocked or s]}"
                            + (
                                f"\n/ai {'перерасход' if blocked == 'overrun' else 'сверка'} {job.hex} СУММА"
                                if s == "review"
                                else ""
                            )
                            for k, s, job, _, _, _, _, blocked in jobs
                        ),
                    ]
                )
            )
        button("Очередь", "queue")
        setting = db.execute(
            "SELECT preview FROM summary_settings WHERE bot_id=%s AND owner_id=%s",
            ai.owner[:2],
        ).fetchone()
        if setting and material_policy.SOURCE_SUMMARIES:
            buttons.append(
                [
                    InlineKeyboardButton(
                        text="Выключить предпросмотр"
                        if setting[0]
                        else "Включить предпросмотр",
                        callback_data=f"sm:preview:{int(not setting[0])}",
                    )
                ]
            )
        button("Чат", "chat")
        button("Интернет", "web")
        button("Организация знаний", "knowledge")
        button("Модели", "models")
        button("Расходы", "budget")
        button(
            "Возобновить фон" if state.paused else "Пауза фоновой обработки",
            f"{'resume' if state.paused else 'pause'}:{state.revision}",
        )
        if models:
            button(
                "Отключить AI" if state.enabled else "Включить AI",
                f"{'off' if state.enabled else 'on'}:{state.revision}",
            )
        status = "подключён" if ai.connected(state) else "отключён"
        if state.failure:
            status += f" · {STATES[state.failure]}"
        return page(
            f"AI {status} · {'тестовый режим' if ai.owner[2] else 'OpenAI'}\nФон {'приостановлен' if state.paused else 'доступен'}\nПорог доплаты {dollars(state.threshold, exact=True)} · /ai порог 0,05"
        )
