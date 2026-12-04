"""Probe restored subscriptions on an ephemeral loopback listener without starting VPN or Telegram."""
import asyncio
import base64
import configparser
import logging
import ssl
import sqlite3
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from aiohttp import ClientConnectionError, ClientSession, ClientTimeout
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config
from app.service import Service, uses
from app.sub import make_app


class PreviewError(Exception):
    """Fixed diagnostic safe to print without credentials."""


def require(condition, reason):
    if not condition:
        raise PreviewError(reason)


async def probe(service, tls=False):
    counts = {"subscriptions": 0, "vless": 0, "awg": 0}
    server = TestServer(make_app(service), host="127.0.0.1", port=config.SUB_PORT if tls else None)
    backend_ssl = None
    if tls and (config.SUB_CERT or config.SUB_KEY):
        backend_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        backend_ssl.load_cert_chain(config.SUB_CERT, config.SUB_KEY)
    await server.start_server(ssl=backend_ssl, access_log=None)
    try:
        async with ClientSession(timeout=ClientTimeout(total=10)) as client:
            def request(path):
                if not tls:
                    return client.get(server.make_url(path), allow_redirects=False)
                # Select loopback explicitly, while preserving the original hostname for routing and certificate validation.
                return client.get(f"https://127.0.0.1:{public.port or 443}{public.path.rstrip('/')}{path}",
                                  server_hostname=public.hostname, headers={"Host": public.netloc},
                                  allow_redirects=False)

            if tls:
                public = urlsplit(config.SUB_URL)
                require(public.scheme == "https" and public.hostname and not public.username,
                        "invalid public HTTPS subscription URL")
                # Also exercise a real TLS handshake when no active subscriptions are available.
                for attempt in range(10):
                    try:
                        async with request("/sub/__migration_nonexistent__") as response:
                            require(response.status == 404, "unexpected response from HTTPS subscription route")
                            break
                    except ClientConnectionError:
                        if attempt == 9:
                            raise PreviewError("HTTPS subscription TLS or listener failed") from None
                        await asyncio.sleep(.5)
            for user in service.db.users(only_enabled=True):
                path = "/sub/" + quote(user["token"], safe="")
                async with request(path) as response:
                    require(response.status == 200 and
                            response.headers.get("profile-web-page-url") == service.sub_url(user),
                            "subscription HTTP or URL mismatch")
                    links = base64.b64decode(await response.read(), validate=True).decode().splitlines()
                counts["subscriptions"] += 1
                if uses(user, "vless"):
                    require(links, "missing VLESS profile")
                    for link in links:
                        uri = urlsplit(link)
                        params = parse_qs(uri.query)
                        require(uri.scheme == "vless" and uri.username == user["uuid"] and
                                params.get("pbk") == [service.db.get("reality_public")] and
                                params.get("sid") == [service.db.get("reality_sid")],
                                "VLESS credentials mismatch")
                        if config.DDNS_IP and not service.self_sni and service.db.get("reality_nosni") == "1":
                            require(uri.hostname == config.DDNS_IP, "VLESS profile contains a different entry IP")
                    counts["vless"] += 1
                if uses(user, "awg") and user["awg_private"]:
                    async with request(path + "/awg.conf") as response:
                        require(response.status == 200, "AWG profile unavailable")
                        conf = configparser.ConfigParser(interpolation=None)
                        conf.read_string(await response.text())
                    require(conf["Interface"]["PrivateKey"] == user["awg_private"] and
                            conf["Peer"]["PublicKey"] == service.db.get("awg_public") and
                            conf["Peer"].get("PresharedKey") == (user["awg_psk"] or None),
                            "AWG credentials mismatch")
                    counts["awg"] += 1
    finally:
        await server.close()
    return counts


def main(tls=False):
    # aiohttp's exception and access loggers may include subscription paths.
    logging.disable(logging.CRITICAL)
    database = (config.DATA_DIR / "vpnbot.db").resolve()
    with tempfile.TemporaryDirectory() as work:
        source = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        copy = sqlite3.connect(Path(work) / "vpnbot.db")
        try:
            source.backup(copy)
        finally:
            source.close()
            copy.close()
        config.DATA_DIR = Path(work)
        config.BIN_DIR = config.DATA_DIR / "bin"
        service = Service()
        try:
            counts = asyncio.run(probe(service, tls=tls))
        finally:
            service.db.close()
    print("TLS preview:" if tls else "loopback preview:", *(f"{name}={value}" for name, value in counts.items()))


if __name__ == "__main__":
    try:
        main(tls=sys.argv[1:] == ["--tls"])
    except PreviewError as exc:
        sys.exit(str(exc))
    except Exception:
        sys.exit("subscription preview failed")
