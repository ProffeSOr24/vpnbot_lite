"""Privileged local coordinator. Only the public status and the one-shot UI request live in /data."""
import argparse
import contextlib
import fcntl
import ipaddress
import json
import os
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

try:
    from . import migration_bundle, migration_transfer
except ImportError:  # standalone host command
    import migration_bundle
    import migration_transfer


BASE = Path("/var/lib/vpnbot-lite-migration")
SOURCE_FENCE = {"stopping", "stopped", "activating", "active", "uncertain", "recovering"}
PUBLIC = {"id", "state", "ip", "old_ip", "preview", "detail", "admin"}


class MigrationError(Exception):
    """Fixed diagnostic safe for the operator and Telegram."""


def read(path):
    return json.loads(path.read_text()) if path.exists() else {}


def save(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as out:
        json.dump(data, out, ensure_ascii=False)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextlib.contextmanager
def locked(state):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "host.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def source_status(project, state, data, phase, detail=""):
    data.update(state=phase, detail=detail)
    save(state / "source.json", data)
    save(project / "data/migration.status", {k: v for k, v in data.items() if k in PUBLIC})


def run(project, *args, timeout=600, capture=False, env=None):
    cmd = subprocess.run(args, cwd=project, stdin=subprocess.DEVNULL, env=env,
                         stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, timeout=timeout)
    if cmd.returncode:
        raise MigrationError(f"Команда {Path(args[0]).name} завершилась с ошибкой ({cmd.returncode}).")
    return cmd.stdout.decode().strip() if capture else None


def envfile(project):
    return dict(line.split("=", 1) for line in (project / ".env").read_text().splitlines()
                if "=" in line and not line.startswith("#"))


def public_ip(value):
    ip = ipaddress.IPv4Address(value)
    if not ip.is_global or ip.is_multicast:
        raise MigrationError("Требуется публичный IPv4.")
    return str(ip)


def old_address(project):
    env = envfile(project)
    domain = env.get("DDNS_DOMAIN", "")
    if not domain.endswith(".duckdns.org") or not env.get("DDNS_TOKEN"):
        raise MigrationError("Для автоматического переключения нужен настроенный DuckDNS.")
    ips = {row[4][0] for row in socket.getaddrinfo(domain, 443, socket.AF_INET, socket.SOCK_STREAM)}
    if len(ips) != 1:
        raise MigrationError("Домен должен указывать на один текущий входной IPv4.")
    old = public_ip(ips.pop())
    if env.get("DDNS_IP") and env["DDNS_IP"] != old:
        raise MigrationError("Текущая DNS-запись отличается от DDNS_IP.")
    return old


def switch_dns(project, ip):
    env = envfile(project)
    query = urlencode({"domains": env["DDNS_DOMAIN"].removesuffix(".duckdns.org"),
                       "token": env["DDNS_TOKEN"], "ip": public_ip(ip)})
    try:
        with urlopen("https://www.duckdns.org/update?" + query, timeout=20) as reply:
            ok = reply.read(32).strip() == b"OK"
    except OSError:
        ok = False
    if not ok:
        raise MigrationError("DuckDNS не подтвердил смену адреса.")


def notify_admins(project, message):
    env = envfile(project)
    for admin in env["ADMIN_IDS"].split(","):
        body = urlencode({"chat_id": admin.strip(), "text": message}).encode()
        try:
            with urlopen("https://api.telegram.org/bot" + env["BOT_TOKEN"] + "/sendMessage",
                         data=body, timeout=5):
                pass
        except OSError:
            pass  # Delivery cannot change ownership of the running deployment.


def compose_stop(project):
    run(project, "docker", "compose", "stop", "--timeout", "30")


def compose_up(project):
    run(project, "docker", "compose", "up", "-d", "--wait", "--wait-timeout", "150")


def restore_local(project, state, data):
    source_status(project, state, data, "recovering")
    if data.get("activation_sent"):
        switch_dns(project, data["old_ip"])
    compose_up(project)
    source_status(project, state, data, "restored", "Домен и сервисы возвращены на исходный VPS.")
    notify_admins(project, "Перенос отменён. VPN запущен на исходном VPS.")


def recover(project, state):
    with locked(state):
        data = read(state / "source.json")
        if data.get("state") == "staging":
            source_status(project, state, data, "failed", "Подготовка прервана. Получите новый код на принимающем VPS.")
            return
        if data.get("state") not in SOURCE_FENCE:
            raise MigrationError("Нет остановленного переезда для восстановления.")
        # Persist intent BEFORE transmission. Lost ACK must be treated as potentially active.
        if data.get("activation_sent"):
            reply = migration_transfer.control(data["ip"], data["credential"], "deactivate")
            if reply.get("state") != "inactive":
                raise MigrationError("Новый сервер не подтвердил остановку. Старый остаётся остановленным.")
        restore_local(project, state, data)


def source_action(project, state, request):
    with locked(state):
        action = request["action"]
        old = read(state / "source.json")
        admin = request.get("admin")
        admins = envfile(project).get("ADMIN_IDS", "").split(",")
        if type(admin) is not int or str(admin) not in [v.strip() for v in admins]:
            raise MigrationError("Запрос администратора недействителен.")
        if action == "stage":
            if old.get("state") not in {None, "failed", "restored", "aborted"}:
                raise MigrationError("Уже есть незавершённый переезд.")
            data = {"id": secrets.token_hex(16), "admin": admin, "ip": public_ip(request["ip"])}
            source_status(project, state, data, "staging")
            try:
                data["old_ip"] = old_address(project)
                if data["ip"] == data["old_ip"]:
                    raise MigrationError("Старый и новый входные адреса совпадают.")
                data["credential"] = migration_transfer.pair(data["ip"], request["code"])
                source_status(project, state, data, "staging")
                with tempfile.TemporaryDirectory(dir=state) as d:
                    archive = Path(d) / "stage.tar.gz"
                    migration_bundle.create(project, archive)
                    reply = migration_transfer.upload(data["ip"], data["credential"], archive, "stage")
                if reply.get("state") != "ready":
                    raise MigrationError("Новый VPS не подтвердил предпросмотр.")
                data["preview"] = reply["preview"]
                source_status(project, state, data, "ready")
            except Exception as exc:
                source_status(project, state, data, "failed", str(exc) if isinstance(exc, MigrationError)
                              else "Не удалось выполнить подготовку; исходный VPN работает.")
                raise
            return
        data = old
        if data.get("id") != request.get("id") or not data or data.get("admin") != admin:
            raise MigrationError("Сессия устарела или принадлежит другому администратору.")
        if action == "abort" and data["state"] in {"ready", "failed"}:
            if data.get("credential"):
                migration_transfer.control(data["ip"], data["credential"], "abort")
            source_status(project, state, data, "aborted")
            return
        if action != "activate" or data["state"] != "ready":
            raise MigrationError("Операция недоступна на текущем этапе.")
        if old_address(project) != data["old_ip"]:
            raise MigrationError("DNS изменился после предпросмотра; повторите подготовку.")
        source_status(project, state, data, "stopping")
        try:
            compose_stop(project)
            source_status(project, state, data, "stopped")
            with tempfile.TemporaryDirectory(dir=state) as d:
                archive = Path(d) / "final.tar.gz"
                migration_bundle.create(project, archive)
                reply = migration_transfer.upload(data["ip"], data["credential"], archive, "final")
            if reply.get("state") != "final":
                raise MigrationError("Финальная копия не подтверждена.")
        except Exception:
            restore_local(project, state, data)
            raise
        data["activation_sent"] = True
        source_status(project, state, data, "activating")
        try:
            reply = migration_transfer.control(data["ip"], data["credential"], "activate")
            if reply.get("state") != "active":
                raise MigrationError("Нет подтверждения запуска.")
        except Exception:
            source_status(project, state, data, "uncertain", "Проверьте новый VPS или выполните migration-recover.")
            raise
        source_status(project, state, data, "active")


def validate_stage(project, state, staged):
    image = (state / "image").read_text().strip()
    run(project, "docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--tmpfs", "/tmp", "--env-file", str(staged / ".env"),
        "-e", "DATA_DIR=/data", "-v", f"{staged}/data:/data:ro", "-v", f"{staged}/data/certs:/certs:ro",
        "-v", f"{project}/scripts/migration_preview.py:/srv/scripts/migration_preview.py:ro",
        image, "python", "/srv/scripts/migration_preview.py")
    if envfile(staged).get("COMPOSE_PROFILES") == "https":
        run(project, "bash", str(project / "scripts/migration_tls_preview.sh"), str(staged), image, "caddy:2.10-alpine")


def target_action(project, state, action, ip=None):
    project, state = Path(project).resolve(), Path(state).resolve()
    with locked(state):
        journal = state / "target.json"
        record = read(journal)
        phase = record.get("state", "idle")
        if action == "status":
            return {"state": phase, "preview": record.get("preview", {})}
        if action in {"stage", "final"}:
            if phase not in ({"idle", "ready"} if action == "stage" else {"ready", "final"}):
                raise MigrationError("Недопустимый этап загрузки.")
            if (project / ".env").exists() or (project / "data/vpnbot.db").exists():
                raise MigrationError("На целевом VPS уже есть рабочая установка.")
            staged = state / "staged"
            shutil.rmtree(staged, ignore_errors=True)
            preview = migration_bundle.extract(state / f"{action}.tar.gz", staged, public_ip(ip))
            validate_stage(project, state, staged)
            record = {"state": "ready" if action == "stage" else "final", "preview": preview, "ip": ip}
            save(journal, record)
        elif action == "activate" and phase == "final":
            record["state"] = "installing"
            save(journal, record)
            if (project / ".env").exists() or (project / "data").exists():
                raise MigrationError("Целевой каталог перестал быть чистым.")
            staged = state / "staged"
            for name in ("data", "site", "Caddyfile", ".env"):
                src = staged / name
                if src.is_dir():
                    shutil.copytree(src, project / name, dirs_exist_ok=(name == "site"))
                else:
                    shutil.copy2(src, project / name)
            run(project, "./vpn.sh", "migration-save-baseline")
            run(project, "./vpn.sh", "migration-start-target")
            switch_dns(project, record["ip"])
            record["state"] = "active"
            save(journal, record)
            notify_admins(project, "Переезд завершён. Проверьте прежнюю подписку и подключение Xray и AmneziaWG.")
        elif action == "activate" and phase == "active":
            pass
        elif action == "deactivate":
            if read(state / "source.json").get("state") in SOURCE_FENCE:
                raise MigrationError("Сначала завершите откат следующего переезда.")
            if phase in {"active", "installing", "deactivating"} and (project / ".env").exists():
                record["state"] = "deactivating"
                save(journal, record)
                compose_stop(project)
            record["state"] = "inactive"
            save(journal, record)
        elif action == "abort" and phase in {"idle", "ready", "final", "aborted"}:
            record = {"state": "aborted"}
            save(journal, record)
        else:
            raise MigrationError("Операция недоступна на текущем этапе.")
        if record["state"] in {"active", "inactive", "aborted"}:
            for name in ("stage.tar.gz", "final.tar.gz"):
                (state / name).unlink(missing_ok=True)
            shutil.rmtree(state / "staged", ignore_errors=True)
        return record


def reset_pairing(project, state):
    """Receiver service must be stopped before discarding an unfinished pairing."""
    with locked(state):
        if (project / ".env").exists() or (project / "data").exists():
            raise MigrationError("Сброс разрешён только на чистом принимающем VPS.")
        if read(state / "target.json").get("state") not in {None, "aborted", "ready"}:
            raise MigrationError("Финальная передача уже началась. Проверьте migration-status.")
        for name in ("target.json", "transport.json", "transport.crt", "transport.key", "stage.tar.gz"):
            (state / name).unlink(missing_ok=True)
        shutil.rmtree(state / "staged", ignore_errors=True)


def check_running_allowed(state):
    if read(state / "source.json").get("state") in SOURCE_FENCE:
        raise MigrationError("Исходный сервер остановлен для переезда. Используйте migration-status или migration-recover.")
    if read(state / "target.json").get("state") in {"installing", "deactivating", "inactive"}:
        raise MigrationError("Этот получатель ещё не активен или уже остановлен.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["dispatch", "recover", "status", "guard", "reset-pairing"])
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--state", type=Path, default=BASE)
    args = parser.parse_args()
    state, project = args.state, args.project.resolve()
    if args.action == "guard":
        check_running_allowed(state)
    elif args.action == "dispatch":
        request = project / "data/migration.request"
        fd = os.open(request, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as inp:
            if not stat.S_ISREG(os.fstat(inp.fileno()).st_mode):
                raise MigrationError("Некорректный файл запроса.")
            raw = inp.read(4097)
        request.unlink()
        if len(raw) > 4096:
            raise MigrationError("Запрос слишком длинный.")
        source_action(project, state, json.loads(raw))
    elif args.action == "reset-pairing":
        reset_pairing(project, state)
    elif args.action == "recover":
        recover(project, state)
    else:
        source = read(state / "source.json")
        print(json.dumps({"source": {k:v for k,v in source.items() if k in PUBLIC},
                          "target": read(state / "target.json")}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never log credentials, signed URLs, request bodies or raw network exceptions.
        sys.exit(str(exc) if isinstance(exc, MigrationError) else f"Не удалось завершить операцию ({type(exc).__name__}).")
