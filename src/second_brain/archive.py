"""Owner's local archive command."""

import argparse
import fcntl
import json
import os
import sys
from pathlib import Path
from typing import Any, Never

from second_brain.archive_backup import snapshot
from second_brain.archive_copy import (
    WorkingConflict,
    prepare,
    read_journal,
    saved_summary,
)
from second_brain.archive_inspect import changes, inspect
from second_brain.archive_paths import (
    Layout,
    directory,
    pause_file,
    read_file,
    write_json,
)
from second_brain.vault import private_directory


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise ValueError("Invalid arguments")


def run(argv: list[str] | None = None) -> int:
    parser = Parser(description="Локальный импорт архива", allow_abbrev=False)
    parser.add_argument(
        "action",
        choices=["inspect", "backup", "prepare", "resume", "verify", "stop"],
        help="Осмотр, резервирование, подготовка, продолжение, проверка или остановка",
    )
    for key in ("vault", "telegram", "report", "target", "backup"):
        parser.add_argument(
            "--" + key, type=Path, required=key not in {"vault", "telegram"}
        )
    parser.add_argument(
        "--saved-account",
        type=int,
        help="Подтверждённый ID аккаунта для экспорта без ID",
    )
    parser.add_argument("--approve", help="Отпечаток согласованного плана")
    parser.add_argument(
        "--independent", action="append", help="Независимая копия с общим UUID"
    )
    args = parser.parse_args(argv)
    layout = Layout(args.vault, args.telegram, args.report, args.target, args.backup)
    layout.validate()
    if args.action != "inspect":
        with directory(layout.report, output=True):
            pass
    with private_directory(args.report) as folder:
        if args.action != "stop":
            fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous: dict[str, Any] = {}
        if "report.json" in os.listdir(folder):
            previous = json.loads(read_file(layout.report, Path("report.json")))
            if previous["plan"]["roots"]["report"] != str(layout.report) or previous[
                "plan"
            ]["roots"]["target"] != str(layout.target):
                raise ValueError("Wrong report directory")
        elif args.action != "inspect" or os.listdir(folder):
            raise ValueError("Unclaimed report directory")
        if args.action in ("stop", "resume"):
            journal = read_journal(layout)
            if (
                previous["plan"]["roots"] != layout.roots()
                or previous["fingerprint"] != journal["approved"]
            ):
                raise ValueError("Wrong import")
            pause_file(
                layout.report,
                folder,
                "stop.json",
                journal["approved"],
                stop=args.action == "stop",
            )
            if args.action == "stop":
                print("Запрошена остановка до следующей записи.")
                return 0
        independent = args.independent or []
        if args.action != "inspect":
            independent = [
                r["path"]
                for r in previous.get("plan", {}).get("entries", [])
                if r["action"] == "new_id"
            ]
        account = args.saved_account
        prior = previous.get("plan", {}).get("telegram", {})
        if account is None and args.action != "inspect":
            account = prior.get("id")
        report = inspect(layout, tuple(independent), step=args.action, account=account)
        if (
            args.saved_account is None
            and account is not None
            and prior != report["plan"]["telegram"]
            and layout.telegram
        ):
            # An earlier manual binding covers only the selected branch.
            report = inspect(layout, tuple(independent), step=args.action)
        if previous.get("plan") == report["plan"] and previous.get("backup"):
            report["backup"] = previous["backup"]
        if previous:
            report["changes"] = changes(previous["plan"], report["plan"])
        else:
            report["changes"] = []
        saved_summary(layout, folder, report)
        status = 0
        if args.action != "inspect":
            if previous.get("plan") != report["plan"]:
                print("План изменился. Проверьте обновлённый отчёт.", file=sys.stderr)
                status = 2
            elif report["space"]["insufficient"]:
                status = 2
            elif args.action == "backup":
                snapshot(layout, report, create=True)
                print(
                    f"Резервная копия проверена. Восстановлено файлов {report['backup']['restored']}."
                )
            else:
                if args.action == "prepare" and (
                    not previous.get("backup") or args.approve != report["fingerprint"]
                ):
                    print(
                        "Нужны проверенная копия и согласие на этот план.",
                        file=sys.stderr,
                    )
                    return 2
                snapshot(layout, report, create=False)
                try:
                    prepare(layout, folder, report, args.action)
                except WorkingConflict:
                    print(
                        "Проверьте конфликты рабочей копии в отчёте.", file=sys.stderr
                    )
                    status = 2
        layout.validate()
        with directory(layout.report, output=True) as current:
            if not os.path.sameopenfile(folder, current):
                raise OSError("Report directory moved")
        write_json(folder, "report.json", report)
    for source, counts in report["totals"].items():
        label = "Obsidian" if source == "vault" else "Избранное"
        print(
            f"{label} · готовы {counts['ready']} · исключены {counts['excluded']} · требуют решения {counts['review']}"
        )
    print(
        f"Изменений в плане {len(report['changes'])} · предупреждений о вложениях {report['attachments']['warnings']}"
    )
    if saved := report.get("saved"):
        if saved["missing_journal"]:
            print(
                "Нет журнала для этого назначения. Сверьте его копию и рабочую папку."
            )
        else:
            print(
                f"Избранное · новых в плане {saved['new']} · записано {saved['written']} · "
                f"без изменений {saved['unchanged']} · нет на месте {saved['missing']} · "
                f"перемещено {saved['moved']} · изменено {saved['changed']} · "
                f"изменений в экспорте у прежних записей {saved['source_changed']}"
            )
    if "verified" in report.get("working", {}):
        print(
            f"Проверено файлов {report['working']['verified']} · изменившихся адресов {len(report['working']['links_changed'])}"
        )
    if report["space"]["insufficient"]:
        print("Недостаточно места для копий.")
    return status


def main(argv: list[str] | None = None) -> int:
    try:
        return run(argv)
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        print(
            "Импорт остановлен. Проверьте разделение папок, доступ, план, резервную копию и изменения в рабочей папке.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
