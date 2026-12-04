"""One-time, certificate-pinned HTTPS handoff between VPN Bot Lite hosts."""
import argparse
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = 24443
PAIR_TTL = 15 * 60
SESSION_TTL = 7 * 86400
MAX_ARCHIVE = 512 * 1024 * 1024
ACTIONS = {"activate", "deactivate", "abort", "status"}
PHASES = {"stage", "final"}
TOKEN = re.compile(r"([0-9a-f]{64})\.([A-Za-z0-9_-]{43})")


class MigrationError(RuntimeError):
    pass


def target_action(project, state, action, *, ip):
    if __package__:
        from .migration_host import target_action as run
    else:
        from migration_host import target_action as run
    return run(project, state, action, ip=ip)


def _request(ip, credential, action, body=b"", *, port=PORT):
    address = str(ipaddress.IPv4Address(ip))
    match = TOKEN.fullmatch(credential)
    if not match:
        raise MigrationError("Неверный формат кода переноса")
    fingerprint, secret = match.groups()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    # The SSH-console fingerprint is our trust anchor for this temporary service.
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    conn = http.client.HTTPSConnection(address, port, context=context, timeout=15)
    try:
        conn.connect()
        conn.auto_open = False
        peer = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
        if not hmac.compare_digest(peer, fingerprint):
            raise MigrationError("Отпечаток сертификата нового VPS не совпал")
        conn.sock.settimeout(900)
        size = len(body) if isinstance(body, bytes) else os.fstat(body.fileno()).st_size
        conn.request("POST", "/" + action, body, {
            "Authorization": "Bearer " + secret, "Content-Length": str(size),
        })
        response = conn.getresponse()
        data = response.read(64 * 1024 + 1)
        if len(data) > 64 * 1024:
            raise MigrationError("Слишком большой ответ сервера")
        reply = json.loads(data)
        if response.status != 200 or not isinstance(reply, dict):
            detail = reply.get("error") if isinstance(reply, dict) else None
            raise MigrationError(detail or f"Ошибка сервера HTTP {response.status}")
        return reply
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise MigrationError(f"Ошибка связи с новым VPS: {type(exc).__name__}") from exc
    finally:
        conn.close()


def pair(ip, code, *, port=PORT):
    reply = _request(ip, code, "pair", str(ipaddress.IPv4Address(ip)).encode(), port=port)
    return code.split(".", 1)[0] + "." + reply["session"]


def upload(ip, credential, path, phase, *, port=PORT):
    if phase not in PHASES:
        raise ValueError("Unknown upload phase")
    with Path(path).open("rb") as stream:
        return _request(ip, credential, phase, stream, port=port)


def control(ip, credential, action, *, port=PORT):
    if action not in ACTIONS:
        raise ValueError("Unknown migration action")
    return _request(ip, credential, action, port=port)


class Receiver:
    def __init__(self, project, state, ip=None):
        self.project = Path(project).resolve()
        self.state = Path(state).resolve()
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.state.chmod(0o700)
        self.lock = threading.Lock()
        self.attempts = {}
        self.record = self.state / "transport.json"
        self.key = self.state / "transport.key"
        self.cert = self.state / "transport.crt"
        if self.record.exists():
            self.info = json.loads(self.record.read_text())
        else:
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec",
                            "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "30",
                            "-subj", "/CN=vpnbot-migration", "-keyout", str(self.key),
                            "-out", str(self.cert)], check=True, capture_output=True)
            self.key.chmod(0o600)
            self.info = {"pair": "", "session_hash": "", "ip": ""}
        if ip and self.info["ip"] and str(ipaddress.IPv4Address(ip)) != self.info["ip"]:
            raise MigrationError("Адрес активной миграции отличается от указанного")
        if ip:
            self.info["ip"] = str(ipaddress.IPv4Address(ip))
        if not self.info["session_hash"] and time.time() >= self.info.get("expires", 0):
            self.info.update(pair=secrets.token_urlsafe(32), expires=time.time() + PAIR_TTL)
        self.save()

    def save(self):
        with tempfile.NamedTemporaryFile(dir=self.state, delete=False, mode="w") as out:
            json.dump(self.info, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(out.name, self.record)

    @property
    def code(self):
        return _show_code(self.state)

    def authenticate(self, secret, pairing, address):
        now = time.time()
        failures, reset = self.attempts.get(address, (0, now + 60))
        if now >= reset:
            failures, reset = 0, now + 60
        if failures >= 8:
            return False
        expected = self.info["pair"] if pairing else self.info["session_hash"]
        supplied = secret if pairing else hashlib.sha256(secret.encode()).hexdigest()
        if now < self.info["expires"] and expected and hmac.compare_digest(supplied, expected):
            self.attempts.pop(address, None)
            return True
        if len(self.attempts) >= 1024:
            self.attempts = {k: v for k, v in self.attempts.items() if v[1] > now}
            if address not in self.attempts and len(self.attempts) >= 1024:
                return False
        self.attempts[address] = failures + 1, reset
        return False

    def receive(self, stream, size, phase):
        # Keep the last confirmed archive if a repeat upload fails validation.
        archive = self.state / (phase + ".tar.gz")
        with tempfile.TemporaryDirectory(dir=self.state) as tmp:
            candidate, previous = Path(tmp) / "incoming", Path(tmp) / "previous"
            with candidate.open("wb") as out:
                while size:
                    chunk = stream.read(min(size, 1024 * 1024))
                    if not chunk:
                        raise ValueError("Incomplete upload")
                    out.write(chunk)
                    size -= len(chunk)
                out.flush()
                os.fsync(out.fileno())
            if archive.exists():
                os.link(archive, previous)
            os.replace(candidate, archive)
            try:
                return target_action(self.project, self.state, phase, ip=self.info["ip"])
            except Exception:
                if previous.exists():
                    os.replace(previous, archive)
                else:
                    archive.unlink(missing_ok=True)
                raise


def _show_code(state):
    info = json.loads((state / "transport.json").read_text())
    if not info["pair"] or time.time() >= info["expires"]:
        raise MigrationError("Код уже использован или истёк")
    der = ssl.PEM_cert_to_DER_cert((state / "transport.crt").read_text())
    return hashlib.sha256(der).hexdigest() + "." + info["pair"]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def reply(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        action = self.path[1:]
        if action not in ACTIONS | PHASES | {"pair"}:
            return self.reply(404, {"error": "Неизвестная операция"})
        try:
            lengths = self.headers.get_all("Content-Length", [])
            size = int(lengths[0]) if len(lengths) == 1 and "Transfer-Encoding" not in self.headers else -1
        except ValueError:
            size = -1
        limit = MAX_ARCHIVE if action in PHASES else (15 if action == "pair" else 0)
        if not 0 <= size <= limit:
            return self.reply(413, {"error": "Недопустимый размер запроса"})
        receiver = self.server.receiver
        auth = self.headers.get("Authorization", "")
        secret = auth[7:] if auth.startswith("Bearer ") else ""
        if not receiver.lock.acquire(blocking=False):
            return self.reply(409, {"error": "На новом VPS уже выполняется операция"})
        try:
            if not receiver.authenticate(secret, action == "pair", self.client_address[0]):
                return self.reply(403, {"error": "Код неверен, истёк или уже использован"})
            if action == "pair":
                ip = str(ipaddress.IPv4Address(self.rfile.read(size).decode()))
                if receiver.info["ip"] and ip != receiver.info["ip"]:
                    return self.reply(409, {"error": "Адрес нового VPS не совпал"})
                session = secrets.token_urlsafe(32)
                receiver.info.update(ip=ip, pair="", session_hash=hashlib.sha256(session.encode()).hexdigest(),
                                     expires=time.time() + SESSION_TTL)
                receiver.save()
                result = {"session": session}
            elif action in PHASES:
                result = receiver.receive(self.rfile, size, action)
            else:
                result = target_action(receiver.project, receiver.state, action, ip=receiver.info["ip"])
        except Exception as exc:
            # Host exceptions may contain command output or secret paths. Keep those local.
            print(f"migration {action}: {type(exc).__name__}", file=sys.stderr, flush=True)
            return self.reply(409, {"error": "Операция на новом VPS не завершилась"})
        finally:
            receiver.lock.release()
        self.reply(200, result)


class Server(ThreadingHTTPServer):
    def __init__(self, address, receiver, context):
        self.receiver, self.context = receiver, context
        self.slots = threading.BoundedSemaphore(12)
        super().__init__(address, Handler)

    def process_request(self, sock, address):
        if self.slots.acquire(blocking=False):
            super().process_request(sock, address)
        else:
            sock.close()

    def process_request_thread(self, sock, address):
        try:
            sock.settimeout(10)
            with self.context.wrap_socket(sock, server_side=True) as tls:
                tls.settimeout(60)
                self.finish_request(tls, address)
        except (OSError, ssl.SSLError):
            pass
        finally:
            sock.close()
            self.slots.release()


def make_server(receiver, host="0.0.0.0", port=PORT):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(receiver.cert, receiver.key)
    return Server((host, port), receiver, context)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "show-code"])
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--ip")
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()
    if args.command == "show-code":
        print(_show_code(args.state))
        return
    receiver = Receiver(args.project, args.state, args.ip)
    with make_server(receiver, port=args.port) as server:
        if sys.stdout.isatty() and receiver.info["pair"]:
            print(receiver.code, flush=True)
        server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except (MigrationError, OSError, ValueError) as exc:
        sys.exit(str(exc))
