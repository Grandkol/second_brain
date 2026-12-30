"""Standalone host check. No dependency on the application or its Python environment."""

import http.client
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree

LABELS = {
    "disk": "На диске осталось менее 15%",
    "memory": "Память занята более чем на 90%",
    "sync": "Сбой Syncthing",
    "backup": "Проверьте резервное копирование",
    "bot": "Получатель Telegram остановлен",
    "database": "База или проверка приложения недоступна",
    "history": "Недоступна история версий",
    "vault": "Проверьте хранилище",
    "conflict": "Есть конфликты синхронизации",
    "privacy": "Проверьте ограничения чата",
    "queue": "Задержка очереди",
    "reminders": "Задержка напоминаний",
    "ai": "Проверьте ошибки и расходы AI",
    "network": "Служба Tailscale остановлена",
    "heartbeat": "Внешняя проверка недоступна",
}
STATE = Path("/var/lib/second-brain-monitor/status.json")
VAULT = Path("/srv/second-brain/test-vault")


def output(*args: str) -> str:
    return subprocess.run(
        args, capture_output=True, check=True, timeout=20, text=True
    ).stdout.strip()


def unit(name: str) -> str:
    return output("systemctl", "show", name, "-p", "ActiveState", "--value")


def sync_ok() -> bool:
    root = ElementTree.parse("/var/lib/sbvault/sync/config.xml")
    gui = root.find("gui")
    if gui is None or gui.get("tls") == "true":
        return False
    host, _, port = (gui.findtext("address") or "").partition(":")
    if host != "127.0.0.1" or not port.isdecimal():
        return False
    for folder in root.findall("folder"):
        if Path(folder.get("path", "")) != VAULT:
            continue
        if folder.get("paused") == "true":
            return False
        client = http.client.HTTPConnection(host, int(port), timeout=5)
        try:
            client.request(
                "GET",
                "/rest/db/status?" + urlencode({"folder": folder.get("id")}),
                headers={"X-API-Key": gui.findtext("apikey") or ""},
            )
            response = client.getresponse()
            if response.status != 200:
                return False
            data = json.loads(response.read())
            return (
                data.get("state") != "error"
                and not data.get("errors")
                and not data.get("pullErrors")
            )
        finally:
            client.close()
    return False


def heartbeat(url: str) -> None:
    endpoint = urlsplit(url)
    if (
        endpoint.scheme != "https"
        or not endpoint.hostname
        or endpoint.username is not None
    ):
        raise ValueError("Invalid heartbeat")
    client = http.client.HTTPSConnection(endpoint.hostname, endpoint.port, timeout=5)
    try:
        client.request(
            "POST",
            (endpoint.path or "/") + ("?" + endpoint.query if endpoint.query else ""),
            b"",
        )
        if not 200 <= client.getresponse().status < 300:
            raise OSError("Heartbeat unavailable")
    finally:
        client.close()


def probe(now: float) -> set[str]:
    issues = set()
    try:
        disk = shutil.disk_usage(VAULT)
    except OSError:
        issues.add("vault")
        disk = shutil.disk_usage("/")
    if disk.free * 100 < disk.total * 15:
        issues.add("disk")
    memory = {
        fields[0]: int(fields[1])
        for line in Path("/proc/meminfo").read_text().splitlines()
        if (fields := line.split())
    }
    if memory["MemAvailable:"] * 10 < memory["MemTotal:"]:
        issues.add("memory")
    if unit("tailscaled") != "active":
        issues.add("network")
    backup = unit("second-brain-backup.service")
    latest = Path(os.environ["BACKUP_STATE"]) / "latest.json"
    if (
        backup == "failed"
        or unit("second-brain-backup.timer") != "active"
        or not latest.is_file()
        or not 0 <= now - latest.stat().st_mtime < 2 * 3600
    ):
        issues.add("backup")
    try:
        running = (
            output(
                "docker",
                "inspect",
                "--format",
                "{{.State.Running}}",
                "second-brain-bot-1",
            )
            == "true"
        )
    except (OSError, subprocess.SubprocessError):
        running = False
    if not running:
        issues.add("bot")
    else:
        try:
            codes = json.loads(
                output(
                    "docker",
                    "exec",
                    "second-brain-bot-1",
                    "python",
                    "-B",
                    "-m",
                    "second_brain.diagnostics",
                )
            )
            if not isinstance(codes, list) or not set(codes) <= LABELS.keys():
                raise ValueError("Unknown diagnostics")
            issues.update(codes)
        except (ValueError, OSError, subprocess.SubprocessError):
            issues.add("database")
    try:
        if unit("syncthing@sbvault") != "active" or not sync_ok():
            issues.add("sync")
    except (ValueError, OSError, ElementTree.ParseError, http.client.HTTPException):
        issues.add("sync")
    if url := os.getenv("MONITOR_HEARTBEAT_URL"):
        try:
            heartbeat(url)
        except (ValueError, OSError, http.client.HTTPException):
            issues.add("heartbeat")
    return issues


def notify(issues: list[str]) -> None:
    owner = int(os.environ["TELEGRAM_OWNER_ID"])
    if owner <= 0:
        raise ValueError("Owner must be a private chat")
    text = (
        "Second Brain · Проверки снова проходят."
        if not issues
        else "Second Brain · Проверьте стенд\n"
        + "\n".join(LABELS[key] for key in issues)
    )
    client = http.client.HTTPSConnection("api.telegram.org", timeout=10)
    try:
        client.request(
            "POST",
            "/bot" + os.environ["TELEGRAM_BOT_TOKEN"] + "/sendMessage",
            json.dumps({"chat_id": owner, "text": text}),
            {"Content-Type": "application/json"},
        )
        response = client.getresponse()
        if response.status != 200 or not json.loads(response.read()).get("ok"):
            raise OSError("Alert rejected")
    finally:
        client.close()


def update(state: Path, issues: set[str], now: float, *, send: bool) -> None:
    previous = json.loads(state.read_bytes()) if state.exists() else {}
    counts = {key: min(3, previous.get("counts", {}).get(key, 0) + 1) for key in issues}
    alert = sorted(k for k, n in counts.items() if n >= (3 if k == "memory" else 2))
    last = previous.get("alert", [])
    sent = previous.get("sent", 0)
    if (
        send
        and (alert or not issues)
        and (alert != last or (alert and now - sent >= 3600))
    ):
        notify(alert)
        last = alert
        sent = now
    temporary = state.with_suffix(".tmp")
    temporary.write_text(json.dumps({"counts": counts, "alert": last, "sent": sent}))
    temporary.replace(state)


def main() -> int:
    try:
        now = time.time()
        issues = probe(now)
        update(STATE, issues, now, send=os.getenv("MONITOR_NOTIFY") == "1")
        print(json.dumps({"operation": "monitor", "issues": sorted(issues)}))
        return 0
    except Exception:  # noqa: BLE001 - command exceptions and URLs may contain secrets
        print('{"operation":"monitor","status":"failed"}')
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
