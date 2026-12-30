"""Owner's local archive command."""

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Never
from uuid import uuid4

from second_brain.archive_inspect import changes, inspect
from second_brain.archive_paths import Layout, directory, read_file
from second_brain.vault import private_directory


def write_json(folder: int, name: str, report: dict[str, Any]) -> None:
    temp = uuid4().hex
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(report, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(fd)
        os.replace(temp, name, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        os.unlink(temp, dir_fd=folder)
        raise
    os.fsync(folder)


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise ValueError("Invalid arguments")


def run(argv: list[str] | None = None) -> int:
    parser = Parser(description="Локальный импорт архива", allow_abbrev=False)
    parser.add_argument("action", choices=["inspect"], help="Осмотреть архив")
    for key in ("vault", "telegram", "report", "target", "backup"):
        parser.add_argument(
            "--" + key, type=Path, required=key not in {"vault", "telegram"}
        )
    args = parser.parse_args(argv)
    layout = Layout(args.vault, args.telegram, args.report, args.target, args.backup)
    layout.validate()
    with private_directory(args.report) as folder:
        report = inspect(layout)
        if "report.json" in os.listdir(folder):
            previous = json.loads(read_file(layout.report, Path("report.json")))
            report["changes"] = changes(previous["plan"], report["plan"])
        else:
            report["changes"] = []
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
    if report["space"]["insufficient"]:
        print("Недостаточно места для копий.")
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return run(argv)
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        print(
            "Осмотр остановлен. Проверьте разделение папок, доступ, прошлый отчёт и выбор «Избранного».",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
