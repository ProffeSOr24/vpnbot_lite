"""Portable VPS state: write a private snapshot, verify and unpack only into staging.

The installer and Compose files come from the trusted, version-matched checkout.
Generated core configs, binaries, PID files, logs and updater request files are
deliberately excluded. Archives are plain tar files on private temporary storage;
transport encryption is the caller's responsibility.
"""
import base64
import contextlib
import ipaddress
import os
import re
import shutil
import sqlite3
import stat
import ssl
import tarfile
import tempfile
import uuid
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
DB = "data/vpnbot.db"
HEAD = {"VERSION", ".env", "Caddyfile", DB}
TREES = ("site", "data/caddy", "data/certs")
MAX_BYTES = 512 * 1024 * 1024
MAX_FILES = 16384
ENV_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
ENV_KEYS = set("""
    BOT_TOKEN ADMIN_IDS SERVER_HOST SERVER_COUNTRY XRAY_PORT XHTTP_PORT VLESS SUB_PORT SUB_LISTEN
    AWG_PORT AWG_SUBNET AWG_DNS SUB_URL SUB_CERT SUB_KEY SUB_CERT_DIR DDNS_DOMAIN DDNS_TOKEN DDNS_IP
    BOT_VERSION_URL TZ DECOY_BIND DECOY_PORT SELF_SNI SUB_DOMAIN SUB_HTTPS_PORT COMPOSE_PROFILES
    VPNBOT_IMAGE STEALTH_OLD_XHTTP_PORT STEALTH_OLD_XRAY_PORT VLESS_OLD_DECOY_PORT MTPROTO_PORT
""".split())
SCHEMA = {
    "users": "id name uuid hy_pass token enabled expire_at limit_bytes up down created_at awg_private "
             "awg_public awg_psk awg_ip proto last_seen online_since last_via last_ip tuning",
    "settings": "key value",
    "usage": "day name bytes minutes",
    "metrics": "ts cpu ram disk disk_used",
    "reach_log": "ts state",
}


def environment(path):
    if path.stat().st_size > 256 * 1024:
        raise ValueError("Слишком большой .env")
    values = {}
    for line in path.read_text().splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            match = ENV_LINE.fullmatch(line.strip())
            if not match:
                raise ValueError("Неподдерживаемая строка .env")
            key, value = match.groups()
            if key not in ENV_KEYS or "$" in value or "\x00" in value:
                raise ValueError("Неподдерживаемый параметр окружения: " + key)
            if key in values:
                raise ValueError("Повторяющийся параметр .env: " + key)
            if value.startswith(("'", '"')):
                if len(value) < 2 or value[-1] != value[0]:
                    raise ValueError("Неподдерживаемое значение .env: " + key)
                value = value[1:-1]
            values[key] = value
    if values.get("COMPOSE_PROFILES") not in (None, "", "https"):
        raise ValueError("Неизвестный профиль Compose")
    return values


def _set_env(path, changes):
    lines = []
    remaining = changes.copy()
    for line in path.read_text().splitlines():
        match = ENV_LINE.fullmatch(line.strip())
        if match and match[1] in remaining:
            key = match[1]
            line = f"{key}={remaining.pop(key)}"
        lines.append(line)
    lines.extend(f"{k}={v}" for k, v in remaining.items())
    path.write_text("\n".join(lines) + "\n")


def _regular(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Ожидался обычный файл: " + path.name)
    return path


def _key(value, urlsafe=False):
    if not isinstance(value, str):
        raise ValueError("Отсутствует VPN-ключ")
    data = base64.b64decode(value + "=" * (-len(value) % 4),
                            altchars=b"-_" if urlsafe else None, validate=True)
    if len(data) != 32:
        raise ValueError("Недействительный VPN-ключ")


def _inspect_db(path):
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        objects = db.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
        if any(kind != "table" or "VIRTUAL TABLE" in sql.upper() for kind, _, sql in objects):
            raise ValueError("Посторонние объекты в базе")
        tables = {name for _, name, _ in objects}
        if tables != SCHEMA.keys():
            raise ValueError("Несовместимые таблицы SQLite")
        for table, fields in SCHEMA.items():
            columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            if columns != set(fields.split()):
                raise ValueError("Несовместимая таблица: " + table)
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Повреждена база SQLite")
        settings = dict(db.execute("SELECT key,value FROM settings"))
        for key in ("awg_public", "awg_private", "reality_public", "reality_private"):
            _key(settings.get(key), urlsafe=key.startswith("reality_"))
        if not re.fullmatch(r"(?:[a-fA-F0-9]{2}){1,8}", settings.get("reality_sid", "")):
            raise ValueError("Недействительный REALITY short ID")
        tokens, names, uuids = set(), set(), set()
        for name, token, uid, public, private, psk, ip in db.execute(
            "SELECT name,token,uuid,awg_public,awg_private,awg_psk,awg_ip FROM users"
        ):
            uuid.UUID(uid)
            ipaddress.IPv4Address(ip)
            if not name or not token or token in tokens or uid in uuids or name in names:
                raise ValueError("Неполные или повторяющиеся идентификаторы пользователя")
            tokens.add(token)
            uuids.add(uid)
            names.add(name)
            _key(public)
            for value in (private, psk):  # Imported peers can be public-only.
                if value:
                    _key(value)
        return len(names), settings


def _cert_names(env):
    names = []
    for field in ("SUB_CERT", "SUB_KEY"):
        val = env.get(field)
        if val:
            p = PurePosixPath(val)
            if p.parent != PurePosixPath("/certs") or p.name in (".", ".."):
                raise ValueError(field + " должен указывать на файл в /certs")
            names.append(p.name)
    if len(names) == 1:
        raise ValueError("Для HTTPS нужна пара сертификат/ключ")
    return names


def _summary(root):
    version = (root / "VERSION").read_text().strip()
    if version != (ROOT / "VERSION").read_text().strip():
        raise ValueError("Версии исходного и нового checkout различаются")
    env = environment(root / ".env")
    if any((key.startswith("COMPOSE_") and key != "COMPOSE_PROFILES") or key.startswith("DOCKER_")
           for key in env) or env.get("COMPOSE_PROFILES", "") not in {"", "https"}:
        raise ValueError("Неподдерживаемые параметры запуска Docker Compose")
    admins = [int(x) for x in env.get("ADMIN_IDS", "").split(",") if x.strip()]
    if not admins or min(admins) <= 0 or not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", env.get("BOT_TOKEN", "")):
        raise ValueError("Не настроены BOT_TOKEN и ADMIN_IDS")
    if env.get("DDNS_DOMAIN") and not env.get("DDNS_TOKEN"):
        raise ValueError("Отсутствует токен DuckDNS")
    if env.get("SUB_CERT_DIR") not in (None, "", "./data/certs", "data/certs"):
        raise ValueError("Внешний каталог сертификатов в снимке")
    names = _cert_names(env)
    if names:
        cert, key = (_regular(root / "data/certs" / name) for name in names)
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key, password=b"")
    users, settings = _inspect_db(root / DB)
    host = env.get("SERVER_HOST") or settings.get("host") or ""
    try:
        ipaddress.IPv4Address(host)
        static = True
    except ValueError:
        static = False
    return {"version": version, "users": users, "admin_ids": admins,
            "domain": env.get("DDNS_DOMAIN") or host,
            "old_ip": env.get("DDNS_IP") or settings.get("ddns_ip") or (host if static else ""),
            "static_ip": static}


def _tree(path):
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Ожидался обычный каталог: " + path.name)
    for entry in path.iterdir():
        if stat.S_ISDIR(entry.lstat().st_mode):
            yield from _tree(entry)
        else:
            yield _regular(entry)


def _snapshot_db(source, target):
    _regular(source)
    with contextlib.closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
        with contextlib.closing(sqlite3.connect(target)) as dst:
            if src.execute("PRAGMA page_count").fetchone()[0] * src.execute("PRAGMA page_size").fetchone()[0] > MAX_BYTES:
                raise ValueError("Слишком большая база данных")
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")


def create(root, archive):
    root, archive = Path(root), Path(archive)
    if (root / "data").is_symlink():
        raise ValueError("Ссылка вместо каталога data")
    with tempfile.TemporaryDirectory(dir=archive.parent) as tmp:
        stage = Path(tmp)
        (stage / "data").mkdir()
        size = count = 0

        def copy(src, rel):
            nonlocal size, count
            size += _regular(src).stat().st_size
            count += 1
            if count > MAX_FILES or size > MAX_BYTES:
                raise ValueError("Превышен размер снимка")
            target = stage / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)

        for rel in (".env", "Caddyfile", "VERSION"):
            copy(root / rel, rel)
        _snapshot_db(root / DB, stage / DB)
        size += (stage / DB).stat().st_size
        env = environment(stage / ".env")
        for rel in TREES:
            tree = root / rel
            if tree.exists() or tree.is_symlink():
                for path in _tree(tree):
                    copy(path, path.relative_to(root))
        external = env.get("SUB_CERT_DIR")
        if external:
            source = (root / external).absolute()
            if source != (root / "data/certs").absolute():
                if not _cert_names(env):
                    raise ValueError("SUB_CERT_DIR без выбранной пары сертификат/ключ")
                for name in _cert_names(env):
                    copy(source / name, Path("data/certs") / name)
            _set_env(stage / ".env", {"SUB_CERT_DIR": "./data/certs"})
        summary = _summary(stage)
        if size > MAX_BYTES:
            raise ValueError("Превышен размер снимка")
        with tempfile.NamedTemporaryFile(dir=stage) as stream:
            with tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as tar:
                for rel in sorted(HEAD):
                    tar.add(stage / rel, arcname=rel, recursive=False)
                for rel in TREES:
                    if (stage / rel).exists():
                        for path in _tree(stage / rel):
                            tar.add(path, arcname=path.relative_to(stage), recursive=False)
            stream.flush()
            os.link(stream.name, archive)  # Atomic, private (0600), never clobber.
    return summary


def _unpack(archive, stage):
    size = count = 0
    seen = set()
    if _regular(archive).stat().st_size > MAX_BYTES + 2 * 1024 * MAX_FILES:
        raise ValueError("Снимок слишком велик")
    with tarfile.open(archive, mode="r:") as tar:
        for member in tar:
            name = member.name
            rel = PurePosixPath(name)
            if (not member.isfile() or member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
                    or name != str(rel) or rel.is_absolute() or ".." in rel.parts
                    or name in seen or "\\" in name or len(name) > 1024 or member.size < 0
                    or not (name in HEAD or any(name.startswith(p + "/") for p in TREES))):
                raise ValueError("Недопустимый элемент снимка")
            count += 1
            size += member.size
            if count > MAX_FILES or size > MAX_BYTES:
                raise ValueError("Превышен размер снимка")
            seen.add(name)
            path = stage / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(member) as src, path.open("xb") as dst:
                os.fchmod(dst.fileno(), 0o600)
                shutil.copyfileobj(src, dst)
            if path.stat().st_size != member.size:
                raise ValueError("Неполный файл в архиве")
    if not HEAD.issubset(seen):
        raise ValueError("В снимке отсутствуют обязательные файлы")


def _adapt(root, env, new_ip, old_ip):
    # The receiver builds from its own trusted checkout; never execute an image
    # chosen by an incoming .env (install may later choose its own image_ref).
    changes = {"DDNS_IP": new_ip, "VPNBOT_IMAGE": "vpnbot-lite:local"}
    for key in ("SERVER_HOST", "DECOY_BIND", "SUB_LISTEN"):
        val = env.get(key)
        try:
            ip = ipaddress.IPv4Address(val)
        except ValueError:
            continue
        if not ip.is_loopback and not ip.is_unspecified:
            changes[key] = new_ip
    url = env.get("SUB_URL", "")
    if old_ip and urlsplit(url).hostname == old_ip:
        changes["SUB_URL"] = url.replace("://" + old_ip, "://" + new_ip, 1)
    _set_env(root / ".env", changes)
    caddy = root / "Caddyfile"

    def bind(match):
        directive = match[0]
        def replace(m):
            ip = ipaddress.IPv4Address(m[0])
            return str(ip) if ip.is_loopback or ip.is_unspecified else new_ip
        return re.sub(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])", replace, directive)

    caddy.write_text(re.sub(r"(?m)^[ \t]*bind[ \t]+[^#\n]+", bind, caddy.read_text()))
    with contextlib.closing(sqlite3.connect(root / DB)) as db, db:
        if old_ip:
            db.execute("UPDATE settings SET value=? WHERE key='host' AND value=?", (new_ip, old_ip))
        # No-SNI subscriptions embed this IP. The coordinator updates public DNS
        # explicitly only after the new services are healthy.
        db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('ddns_ip',?)", (new_ip,))


def extract(archive, dest, new_ip):
    dest = Path(dest)
    ip = ipaddress.IPv4Address(new_ip)
    if ip.is_multicast or ip.is_unspecified or ip.is_loopback:
        raise ValueError("Недопустимый входной IPv4")
    if dest.is_symlink() or (dest.exists() and (not dest.is_dir() or any(dest.iterdir()))):
        raise ValueError("Требуется пустая папка для проверки снимка")
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp) / "snapshot"
        stage.mkdir(mode=0o700)
        _unpack(Path(archive), stage)
        summary = _summary(stage)
        _adapt(stage, environment(stage / ".env"), str(ip), summary["old_ip"])
        for rel in TREES:  # include empty mount points in the installed staging tree
            (stage / rel).mkdir(parents=True, exist_ok=True)
        os.replace(stage, dest)
    return dict(summary, new_ip=str(ip))
