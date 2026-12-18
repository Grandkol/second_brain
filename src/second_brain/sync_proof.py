import sys
from pathlib import Path

from second_brain.tasks import InvalidTask, read_task


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Укажите путь к файлу задачи на компьютере.")
    path = Path(sys.argv[1]).absolute()
    try:
        task = read_task(path.parent, Path(path.name))
    except (InvalidTask, OSError):
        raise SystemExit("Проверьте путь, свойства и UUID задачи.") from None
    print(f"/sync {task.id} {task.version}")


if __name__ == "__main__":
    main()
