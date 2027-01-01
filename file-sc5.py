#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ProxyScrape account creator — self-harvesting proxy edition.

Setup:
    export TG_API_ID=123456
    export TG_API_HASH=0123456789abcdef0123456789abcdef
    python3 proxyscrape_bot.py

Optional env:
    HEADLESS=false      watch the browser
    ALLOW_DIRECT=true   fall back to the host IP when the pool is empty
"""

import os
import re
import sys
import time
import json
import random
import string
import base64
import socket
import secrets
import queue
import logging
import asyncio
import datetime
import threading
import subprocess
import requests
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit, unquote

import socks
import urllib3


urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


# ============================================================
#  BOOTSTRAP
# ============================================================

BASE_DIR = Path(__file__).resolve().parent
BOOTSTRAP_MARK = BASE_DIR / ".bootstrap_done"


def bootstrap():
    if BOOTSTRAP_MARK.exists():
        return

    print("[*] Installing Python dependencies...")
    subprocess.check_call([
        sys.executable, "-m", "pip", "install", "--upgrade",
        "playwright>=1.49,<2",
        "telethon>=1.36,<2",
        "requests[socks]>=2.31",
        "PySocks>=1.7.1"
    ])

    print("[*] Installing Chromium...")
    subprocess.check_call([
        sys.executable, "-m", "playwright", "install", "chromium"
    ])

    if sys.platform.startswith("linux"):
        try:
            print("[*] Installing Chromium system dependencies...")
            subprocess.check_call([
                sys.executable, "-m", "playwright", "install-deps", "chromium"
            ])
        except Exception as e:
            print("[!] Could not install all system dependencies:", e)

    BOOTSTRAP_MARK.touch()


bootstrap()

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError


# ============================================================
#  CONFIGURATION
# ============================================================

TG_API_ID = int(os.getenv("TG_API_ID", "123456"))
TG_API_HASH = os.getenv("TG_API_HASH", "0123456789abcdef0123456789abcdef")
TG_PHONE = os.getenv("TG_PHONE", "+989017442940")

BOT_TOKEN = "7321130063:AAG6bn8cTfgNZHXwSgt-whRGEa__2Dufhzo"
BOT_CHAT_ID = "6779342889"

GMAILBOT_USERNAME = "@gmailbot"
GMAIL_SESSION_FILE = BASE_DIR / "gmail_session.session"

ANTI_CAPTCHA_KEY = "3e6ee8f7b20673e0bea1954c1a1dca1b"

PROXIES_FILE = BASE_DIR / "proxies.txt"
CACHE_FILE = BASE_DIR / "proxies_alive.txt"
ACCOUNTS_FILE = BASE_DIR / "accounts.jsonl"
DOWNLOADS_DIR = BASE_DIR / "downloads"
ERRORS_DIR = BASE_DIR / "errors"

DASHBOARD_URL = "https://dashboard.proxyscrape.com/v2"
SIGNUP_URL = f"{DASHBOARD_URL}/sign-up"
VERIFY_URL = f"{DASHBOARD_URL}/verify"
API_BASE = "https://api.proxyscrape.com"
TURNSTILE_SITEKEY = "0x4AAAAAAAFWUVCKyusT9T8r"

HARVEST_HOSTS = (
    ("api.proxyscrape.com", 443),
    ("challenges.cloudflare.com", 443),
)
TARGET_HOSTS = HARVEST_HOSTS + (("dashboard.proxyscrape.com", 443),)

ACCOUNTS_PER_HOUR = 5
MIN_GAP_SECONDS = 8 * 60
MAX_GAP_SECONDS = 16 * 60
MAX_ATTEMPTS_PER_ACCOUNT = 3
MAX_PROXY_SWAPS = 15

MIN_POOL_SIZE = 10
MAX_POOL_SIZE = 150
HARVEST_WORKERS = 80
HARVEST_TIMEOUT = 8
HARVEST_BUDGET = 600
HARVEST_COOLDOWN = 45
BAD_PROXY_SECONDS = 1800
STICKY_SECONDS = 600

WIDGET_WAIT_SECONDS = 22
HEADLESS = os.getenv("HEADLESS", "true").lower() != "false"
CODE_WAIT_SECONDS = 240
ALLOW_DIRECT_FALLBACK = os.getenv("ALLOW_DIRECT", "false").lower() == "true"

UA_HEADER = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

PROXY_SOURCES = [
    ("http", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=http&proxy_format=ipport&format=text"),
    ("http", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt"),
    ("socks5", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt"),
    ("http", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt"),
    ("socks5", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt"),
    ("http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt"),
    ("socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/socks5/data.txt"),
    ("http", "https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt"),
    ("http", "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/http.txt"),
    ("http", "https://raw.githubusercontent.com/mmpx12/proxy-list/master/http.txt"),
    ("http", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/http.txt"),
    ("socks5", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/socks5.txt"),
    ("http", "https://www.proxy-list.download/api/v1/get?type=http"),
    ("socks5", "https://www.proxy-list.download/api/v1/get?type=socks5"),
    ("http", "https://proxyspace.pro/http.txt"),
    ("socks5", "https://proxyspace.pro/socks5.txt"),
]


# ============================================================
#  LOGGING
# ============================================================

for directory in (DOWNLOADS_DIR, ERRORS_DIR):
    directory.mkdir(exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(BASE_DIR / "bot.log", encoding="utf-8")
    ]
)
log = logging.getLogger("proxyscrape-bot")


def short(value, limit=450):
    value = str(value)
    return value if len(value) <= limit else value[:limit] + "..."


# ============================================================
#  TELEGRAM REPORTER
# ============================================================

class TelegramReporter:
    def __init__(self):
        self.api = f"https://api.telegram.org/bot{BOT_TOKEN}"

    def _post(self, method, **kwargs):
        timeout = kwargs.pop("timeout", 60)
        try:
            response = requests.post(f"{self.api}/{method}", timeout=timeout, **kwargs)
            if response.status_code == 429:
                try:
                    delay = response.json().get("parameters", {}).get("retry_after", 3)
                except Exception:
                    delay = 3
                time.sleep(delay)
                response = requests.post(f"{self.api}/{method}", timeout=timeout, **kwargs)
            if not response.ok:
                log.warning("Telegram %s failed: %s", method, short(response.text))
            return response
        except Exception as e:
            log.warning("Telegram %s network error: %s", method, e)
            return None

    def notify(self, text):
        log.info("%s", text)
        self._post(
            "sendMessage",
            data={
                "chat_id": BOT_CHAT_ID,
                "text": short(text, 3500),
                "disable_web_page_preview": True
            }
        )

    def send_document(self, path, caption):
        path = Path(path)
        if not path.exists():
            self.notify(f"⚠️ File not found: {path.name}")
            return
        with path.open("rb") as handle:
            self._post(
                "sendDocument",
                data={"chat_id": BOT_CHAT_ID, "caption": short(caption, 900)},
                files={"document": (path.name, handle, "text/plain")},
                timeout=120
            )

    async def finished(self, result, stats):
        self.notify(
            f"✅ Account #{stats['ok']} created\n\n"
            f"Email: {result['email']}\n"
            f"Password: {result['password']}\n"
            f"Service ID: {result['account_id']}\n"
            f"Device: {result['device_name']}\n"
            f"Proxy: {result['proxy_label']}\n"
            f"Public IP: {result.get('public_ip') or '?'}\n"
            f"HTTP proxies: {result['counts']['http']}\n"
            f"SOCKS proxies: {result['counts']['socks']}"
        )
        for protocol, label in (("http", "HTTP"), ("socks", "SOCKS")):
            await asyncio.to_thread(
                self.send_document,
                result["files"][protocol],
                f"{label} proxies | {result['email']} | {result['account_id']}"
            )


# ============================================================
#  PROXY PRIMITIVES
# ============================================================

class Proxy:
    __slots__ = ("scheme", "host", "port", "username", "password")

    def __init__(self, scheme, host, port, username=None, password=None):
        self.scheme = scheme or "http"
        self.host = host
        self.port = int(port)
        self.username = username or None
        self.password = password or None

    @property
    def server(self):
        return f"{self.scheme}://{self.host}:{self.port}"

    @property
    def url(self):
        auth = ""
        if self.username:
            auth = self.username
            if self.password:
                auth += ":" + self.password
            auth += "@"
        return f"{self.scheme}://{auth}{self.host}:{self.port}"

    @property
    def label(self):
        return self.server

    @property
    def key(self):
        return f"{self.host}:{self.port}"

    def playwright(self):
        data = {"server": self.server}
        if self.username:
            data["username"] = self.username
        if self.password:
            data["password"] = self.password
        return data

    def requests(self):
        return {"http": self.url, "https": self.url}


def parse_proxy(line, default_scheme="http"):
    line = line.strip()
    if not line or line.startswith("#"):
        return None

    if "://" in line:
        parts = urlsplit(line)
        if not parts.hostname or not parts.port:
            return None
        return Proxy(
            parts.scheme or default_scheme,
            parts.hostname,
            parts.port,
            unquote(parts.username) if parts.username else None,
            unquote(parts.password) if parts.password else None
        )

    if "@" in line:
        credentials, address = line.rsplit("@", 1)
        host, _, port = address.partition(":")
        if not host or not port.isdigit():
            return None
        username, _, password = credentials.partition(":")
        return Proxy(default_scheme, host, port, username or None, password or None)

    if ":" in line:
        host, _, port = line.partition(":")
        if not host or not port.isdigit():
            return None
        return Proxy(default_scheme, host, port)

    return None


class ProxyTunnelError(RuntimeError):
    pass


class ChallengeError(RuntimeError):
    pass


class BlockedCountryError(RuntimeError):
    pass


def make_session(proxy, verify=False):
    session = requests.Session()
    session.headers.update({"User-Agent": UA_HEADER})
    session.verify = verify
    if proxy:
        session.proxies.update(proxy.requests())
    return session


def probe_tunnel(proxy, host, port=443, timeout=HARVEST_TIMEOUT):
    if proxy is None:
        return False

    try:
        if proxy.scheme.startswith("socks"):
            sock = socks.socksocket()
            sock.set_proxy(
                socks.SOCKS5 if proxy.scheme.startswith("socks5") else socks.SOCKS4,
                proxy.host, proxy.port,
                username=proxy.username, password=proxy.password
            )
            sock.settimeout(timeout)
            sock.connect((host, port))
            sock.close()
            return True

        with socket.create_connection((proxy.host, proxy.port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            request = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
            if proxy.username:
                token = base64.b64encode(
                    f"{proxy.username}:{proxy.password or ''}".encode()
                ).decode()
                request += f"Proxy-Authorization: Basic {token}\r\n"
            request += "Connection: keep-alive\r\n\r\n"
            sock.sendall(request.encode())
            head = sock.recv(512).decode("latin-1", "replace")

        status = head.split("\r\n", 1)[0]
        return " 200" in status
    except Exception:
        return False


def preflight(proxy, url=SIGNUP_URL, timeout=HARVEST_TIMEOUT):
    """Real HTTPS GET through the proxy: proves TLS + HTTP actually work."""
    if proxy is None:
        return

    session = make_session(proxy)
    try:
        response = session.get(url, timeout=(timeout, timeout), allow_redirects=False)
    except Exception as error:
        raise ProxyTunnelError(f"{proxy.label} no HTTPS: {type(error).__name__}")
    finally:
        session.close()

    if response.status_code >= 500:
        raise ProxyTunnelError(f"{proxy.label} HTTP {response.status_code} on {url}")


def require_proxy(proxy):
    if proxy is None:
        return
    preflight(proxy, timeout=12)
    for host, port in HARVEST_HOSTS:
        if not probe_tunnel(proxy, host, port, timeout=6):
            raise ProxyTunnelError(f"{proxy.label} cannot tunnel to {host}")


def probe_ip(session):
    """Best-effort public IP + timezone. Never raises."""
    info = {"ip": None, "timezone": None}

    for url, field in (
        ("https://api.ipify.org?format=json", "ip"),
        ("https://ifconfig.me/all.json", "ip_addr"),
        ("https://icanhazip.com", None),
    ):
        try:
            response = session.get(url, timeout=(6, 14))
            if not response.ok:
                continue
            if field:
                info["ip"] = response.json().get(field)
            else:
                info["ip"] = response.text.strip()
            if info["ip"]:
                break
        except Exception:
            continue

    if not info["ip"]:
        return info

    try:
        details = session.get("https://ipapi.co/json/", timeout=(5, 12))
        if details.ok:
            info["timezone"] = details.json().get("timezone")
    except Exception:
        pass
    return info


def is_proxy_failure(error):
    text = str(error).lower()
    needles = (
        "err_proxy", "err_tunnel", "err_connection", "err_name_not_resolved",
        "err_empty_response", "err_timed_out", "err_internet_disconnected",
        "err_cert", "err_ssl", "timeout", "timed out", "407", "502", "503",
        "504", "proxy", "tunnel", "connection reset", "connection refused",
        "no route to host", "unable to connect", "socket", "network", "dns", "eof"
    )
    return any(needle in text for needle in needles)


# ============================================================
#  SELF-HARVESTING PROXY POOL
# ============================================================

class ProxyHarvester:
    def __init__(self):
        self.alive = deque()
        self.pending = deque()
        self.seen = set()
        self.bad_until = {}
        self.lock = threading.Lock()
        self.last_harvest = 0.0
        self.harvesting = threading.Lock()
        self.sticky = None
        self.sticky_at = 0.0

    def seed(self):
        for path in (CACHE_FILE, PROXIES_FILE):
            if not path.exists():
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except Exception:
                continue
            added = 0
            for line in lines:
                proxy = parse_proxy(line)
                if proxy and self._remember(proxy):
                    self.pending.append(proxy)
                    added += 1
            if added:
                log.info("Seeded %d proxies from %s", added, path.name)

    def save(self):
        try:
            with self.lock:
                snapshot = list(self.alive)[:MAX_POOL_SIZE]
            CACHE_FILE.write_text(
                "\n".join(p.url for p in snapshot) + ("\n" if snapshot else ""),
                encoding="utf-8"
            )
        except Exception as e:
            log.debug("Could not write proxy cache: %s", e)

    def _remember(self, proxy):
        with self.lock:
            if proxy.key in self.seen:
                return False
            self.seen.add(proxy.key)
            return True

    def _fetch_source(self, scheme, url):
        try:
            response = requests.get(url, timeout=(6, 15), headers={"User-Agent": UA_HEADER})
            if not response.ok:
                return []
            text = response.text
        except Exception:
            return []

        found = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("<"):
                continue
            match = re.match(r"^([\w.\-]+):(\d{2,5})$", line)
            if not match:
                match = re.match(r"^(?:https?|socks[45])://([\w.\-]+):(\d{2,5})", line)
                if not match:
                    continue
            found.append(Proxy(scheme, match.group(1), match.group(2)))
        return found

    def _is_bad(self, proxy):
        with self.lock:
            return self.bad_until.get(proxy.key, 0) > time.time()

    def _gather(self):
        candidates = []

        while self.pending and len(candidates) < HARVEST_BUDGET:
            proxy = self.pending.popleft()
            if not self._is_bad(proxy):
                candidates.append(proxy)

        if len(candidates) >= HARVEST_BUDGET:
            return candidates[:HARVEST_BUDGET]

        with ThreadPoolExecutor(max_workers=16) as pool:
            futures = [
                pool.submit(self._fetch_source, scheme, url)
                for scheme, url in PROXY_SOURCES
            ]
            for future in futures:
                try:
                    for proxy in future.result():
                        if self._remember(proxy):
                            candidates.append(proxy)
                        if len(candidates) >= HARVEST_BUDGET:
                            break
                except Exception:
                    continue
                if len(candidates) >= HARVEST_BUDGET:
                    break

        random.shuffle(candidates)
        return candidates

    @staticmethod
    def _probe_all(proxy):
        try:
            preflight(proxy)
        except ProxyTunnelError:
            return False
        return all(probe_tunnel(proxy, host, port) for host, port in HARVEST_HOSTS)

    def refill(self, minimum=MIN_POOL_SIZE, force=False):
        if not force:
            with self.lock:
                if len(self.alive) >= minimum:
                    return len(self.alive)
                if time.time() - self.last_harvest < HARVEST_COOLDOWN:
                    return len(self.alive)

        if not self.harvesting.acquire(blocking=False):
            return len(self.alive)

        try:
            with self.lock:
                self.last_harvest = time.time()

            candidates = self._gather()
            if not candidates:
                log.warning("Harvest produced no candidates")
                return len(self.alive)

            log.info("Validating %d proxy candidates...", len(candidates))
            started = time.time()
            accepted = 0

            with ThreadPoolExecutor(max_workers=HARVEST_WORKERS) as pool:
                for proxy, ok in zip(candidates, pool.map(self._probe_all, candidates)):
                    if not ok:
                        continue
                    with self.lock:
                        if len(self.alive) >= MAX_POOL_SIZE:
                            break
                        self.bad_until.pop(proxy.key, None)
                        self.alive.append(proxy)
                    accepted += 1

            log.info(
                "Harvest done: +%d live proxies in %.1fs (pool=%d)",
                accepted, time.time() - started, len(self.alive)
            )
            self.save()
            return len(self.alive)
        finally:
            self.harvesting.release()

    def __len__(self):
        with self.lock:
            return len(self.alive)

    def counts(self):
        with self.lock:
            return len(self.alive), len(self.pending)

    def acquire(self):
        with self.lock:
            if self.sticky and time.time() - self.sticky_at < STICKY_SECONDS:
                if self.bad_until.get(self.sticky.key, 0) <= time.time():
                    proxy = self.sticky
                    try:
                        self.alive.remove(proxy)
                    except ValueError:
                        pass
                    return proxy
            while self.alive:
                proxy = self.alive.popleft()
                if self.bad_until.get(proxy.key, 0) > time.time():
                    continue
                return proxy
        return None

    def mark_good(self, proxy):
        if proxy is None:
            return
        with self.lock:
            self.bad_until.pop(proxy.key, None)
            self.sticky = proxy
            self.sticky_at = time.time()

    def mark_bad(self, proxy, seconds=BAD_PROXY_SECONDS):
        if proxy is None:
            return
        with self.lock:
            self.bad_until[proxy.key] = time.time() + seconds
            if self.sticky is proxy:
                self.sticky = None
        log.warning("Proxy benched for %ds: %s", seconds, proxy.label)


# ============================================================
#  DEVICE FINGERPRINTS
# ============================================================

DEVICE_TEMPLATES = [
    {"name": "Windows 11 Chrome", "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36", "platform": "Win32", "vendor": "Google Inc.", "mobile": False, "width": 1366, "height": 768, "dsf": 1, "hc": 8, "dm": 8},
    {"name": "Windows 10 Chrome", "ua": "Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36", "platform": "Win32", "vendor": "Google Inc.", "mobile": False, "width": 1440, "height": 900, "dsf": 1, "hc": 12, "dm": 16},
    {"name": "Windows 11 Edge", "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0", "platform": "Win32", "vendor": "Google Inc.", "mobile": False, "width": 1536, "height": 864, "dsf": 1.25, "hc": 12, "dm": 12},
    {"name": "MacBook Chrome", "ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36", "platform": "MacIntel", "vendor": "Google Inc.", "mobile": False, "width": 1440, "height": 900, "dsf": 2, "hc": 8, "dm": 8},
    {"name": "MacBook Safari", "ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15", "platform": "MacIntel", "vendor": "Apple Computer, Inc.", "mobile": False, "width": 1512, "height": 982, "dsf": 2, "hc": 10, "dm": 16},
    {"name": "Linux Chrome", "ua": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36", "platform": "Linux x86_64", "vendor": "Google Inc.", "mobile": False, "width": 1366, "height": 768, "dsf": 1, "hc": 6, "dm": 8},
    {"name": "Pixel 8 Android", "ua": "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36", "platform": "Linux armv8l", "vendor": "Google Inc.", "mobile": True, "width": 412, "height": 915, "dsf": 2.625, "hc": 8, "dm": 8},
    {"name": "Pixel 7 Android", "ua": "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Mobile Safari/537.36", "platform": "Linux armv8l", "vendor": "Google Inc.", "mobile": True, "width": 412, "height": 915, "dsf": 2.625, "hc": 8, "dm": 8},
    {"name": "Pixel 6 Android", "ua": "Mozilla/5.0 (Linux; Android 13; Pixel 6) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Mobile Safari/537.36", "platform": "Linux armv8l", "vendor": "Google Inc.", "mobile": True, "width": 412, "height": 915, "dsf": 2.625, "hc": 8, "dm": 8},
    {"name": "Samsung Galaxy S24", "ua": "Mozilla/5.0 (Linux; Android 14; SM-S921B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36", "platform": "Linux armv8l", "vendor": "Google Inc.", "mobile": True, "width": 360, "height": 780, "dsf": 3, "hc": 8, "dm": 8},
    {"name": "Samsung Galaxy S23", "ua": "Mozilla/5.0 (Linux; Android 13; SM-S911B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Mobile Safari/537.36", "platform": "Linux armv8l", "vendor": "Google Inc.", "mobile": True, "width": 360, "height": 780, "dsf": 3, "hc": 8, "dm": 8},
    {"name": "Samsung Galaxy S22", "ua": "Mozilla/5.0 (Linux; Android 13; SM-S901B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Mobile Safari/537.36", "platform": "Linux armv8l", "vendor": "Google Inc.", "mobile": True, "width": 360, "height": 800, "dsf": 3, "hc": 8, "dm": 8},
    {"name": "Samsung Galaxy S21", "ua": "Mozilla/5.0 (Linux; Android 13; SM-G991B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Mobile Safari/537.36", "platform": "Linux armv8l", "vendor": "Google Inc.", "mobile": True, "width": 360, "height": 800, "dsf": 2.75, "hc": 8, "dm": 8},
    {"name": "Xiaomi 13 Android", "ua": "Mozilla/5.0 (Linux; Android 13; 2211133C) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Mobile Safari/537.36", "platform": "Linux armv8l", "vendor": "Google Inc.", "mobile": True, "width": 393, "height": 873, "dsf": 2.75, "hc": 8, "dm": 8},
    {"name": "OnePlus 11 Android", "ua": "Mozilla/5.0 (Linux; Android 13; CPH2449) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Mobile Safari/537.36", "platform": "Linux armv8l", "vendor": "Google Inc.", "mobile": True, "width": 412, "height": 919, "dsf": 2.625, "hc": 8, "dm": 12},
    {"name": "Huawei P60 Android", "ua": "Mozilla/5.0 (Linux; Android 12; LNA-AL00) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Mobile Safari/537.36", "platform": "Linux armv8l", "vendor": "Google Inc.", "mobile": True, "width": 393, "height": 873, "dsf": 2.75, "hc": 8, "dm": 8},
    {"name": "iPhone 15 Pro Safari", "ua": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1", "platform": "iPhone", "vendor": "Apple Computer, Inc.", "mobile": True, "width": 393, "height": 852, "dsf": 3, "hc": 6, "dm": 6},
    {"name": "iPhone 14 Safari", "ua": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1", "platform": "iPhone", "vendor": "Apple Computer, Inc.", "mobile": True, "width": 390, "height": 844, "dsf": 3, "hc": 6, "dm": 6},
    {"name": "iPhone 13 Safari", "ua": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.7 Mobile/15E148 Safari/604.1", "platform": "iPhone", "vendor": "Apple Computer, Inc.", "mobile": True, "width": 390, "height": 844, "dsf": 3, "hc": 6, "dm": 4},
    {"name": "iPhone 12 Safari", "ua": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1", "platform": "iPhone", "vendor": "Apple Computer, Inc.", "mobile": True, "width": 390, "height": 844, "dsf": 3, "hc": 6, "dm": 4},
    {"name": "iPad Safari", "ua": "Mozilla/5.0 (iPad; CPU OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1", "platform": "iPad", "vendor": "Apple Computer, Inc.", "mobile": True, "width": 820, "height": 1180, "dsf": 2, "hc": 8, "dm": 8},
]


class DeviceDeck:
    def __init__(self):
        self.index = 0
        self.order = list(range(len(DEVICE_TEMPLATES)))
        random.shuffle(self.order)

    def next(self):
        if self.index >= len(self.order):
            random.shuffle(self.order)
            self.index = 0

        device = dict(DEVICE_TEMPLATES[self.order[self.index]])
        self.index += 1

        device["width"] = max(320, device["width"] + random.randint(-24, 24))
        device["height"] = max(600, device["height"] + random.randint(-24, 24))
        device["hc"] = random.choice([4, 6, 8, 12, 16])
        device["dm"] = random.choice([4, 8, 12, 16])
        device["color_scheme"] = random.choice(["light", "light", "dark"])
        device["locale"] = random.choice(["en-US", "en-US", "en-GB"])
        device["timezone"] = random.choice([
            "America/New_York", "America/Chicago", "America/Los_Angeles",
            "Europe/London", "Europe/Berlin"
        ])
        return device


STEALTH_JS = """
(device) => {
    const define = (obj, key, value) => {
        try {
            Object.defineProperty(obj, key, {get: () => value, configurable: true});
        } catch (e) {}
    };

    try { delete Object.getPrototypeOf(navigator).webdriver; } catch (e) {}
    define(navigator, 'webdriver', undefined);
    define(navigator, 'platform', device.platform);
    define(navigator, 'vendor', device.vendor);
    define(navigator, 'hardwareConcurrency', device.hc);
    define(navigator, 'deviceMemory', device.dm);
    define(navigator, 'languages', Object.freeze([device.locale, 'en']));
    define(navigator, 'language', device.locale);
    define(navigator, 'plugins', [1, 2, 3, 4, 5]);
    define(navigator, 'mimeTypes', [1, 2]);
    define(navigator, 'maxTouchPoints', device.mobile ? 5 : 0);

    define(window, 'outerWidth', device.width);
    define(window, 'outerHeight', device.height + 85);
    define(window, 'innerWidth', device.width);
    define(window, 'innerHeight', device.height);
    define(screen, 'width', device.width);
    define(screen, 'height', device.height);
    define(screen, 'availWidth', device.width);
    define(screen, 'availHeight', device.height);
    define(screen, 'colorDepth', 24);
    define(screen, 'pixelDepth', 24);

    if (!window.chrome) window.chrome = {runtime: {}};

    const originalQuery = window.navigator.permissions.query;
    window.navigator.permissions.query = (parameters) => {
        if (parameters.name === 'notifications') {
            return Promise.resolve({state: Notification.permission});
        }
        return originalQuery(parameters);
    };

    try {
        const patch = (target) => {
            const original = target.getParameter;
            target.getParameter = function (parameter) {
                if (parameter === 37445) return device.vendor;
                if (parameter === 37446) return 'ANGLE (' + device.vendor + ')';
                return original.call(this, parameter);
            };
        };
        patch(WebGLRenderingContext.prototype);
        if (window.WebGL2RenderingContext) patch(WebGL2RenderingContext.prototype);
    } catch (e) {}
}
"""

TURNSTILE_HOOK_JS = """
(() => {
    let real;

    const patch = (turnstile) => {
        if (!turnstile || turnstile.__hooked) return;
        try {
            const original = turnstile.render.bind(turnstile);
            turnstile.render = function (target, options) {
                try {
                    if (options && typeof options.callback === 'function') {
                        window.__tsCallback = options.callback;
                    }
                } catch (e) {}
                return original(target, options);
            };
            turnstile.__hooked = true;
        } catch (e) {}
    };

    try {
        Object.defineProperty(window, 'turnstile', {
            configurable: true,
            get() { return real; },
            set(value) { real = value; patch(value); }
        });
    } catch (e) {}

    const timer = setInterval(() => {
        if (window.turnstile) patch(window.turnstile);
    }, 200);
    setTimeout(() => clearInterval(timer), 30000);
}
"""


def build_stealth_script(device):
    return f"({STEALTH_JS.strip()})({json.dumps(device, ensure_ascii=True)})"


# ============================================================
#  GMAILBOT MONITOR
# ============================================================

class GmailMonitor:
    def __init__(self):
        self.client = None
        self.loop = None
        self.messages = queue.Queue()
        self.used_codes = set()

    @staticmethod
    def extract_code(text):
        match = re.search(r"\*{4,}\s*([A-Za-z0-9]{6,12})\s*\*{4,}", text)
        if match:
            return match.group(1)
        match = re.search(r"(?<![0-9a-fA-F])[0-9a-fA-F]{10}(?![0-9a-fA-F])", text)
        if match:
            return match.group(0)
        return None

    async def start(self):
        self.loop = asyncio.get_running_loop()
        self.client = TelegramClient(str(GMAIL_SESSION_FILE), TG_API_ID, TG_API_HASH)
        await self.client.connect()

        if not await self.client.is_user_authorized():
            log.info("Telegram login required. A code will be sent to %s", TG_PHONE)
            await self.client.send_code_request(TG_PHONE)
            code = input("Enter Telegram login code: ").strip()
            try:
                await self.client.sign_in(TG_PHONE, code)
            except SessionPasswordNeededError:
                await self.client.sign_in(password=input("Telegram 2FA password: "))

        self.client.add_event_handler(
            self._on_message, events.NewMessage(chats=GMAILBOT_USERNAME)
        )
        log.info("Gmailbot monitoring started")

    async def _on_message(self, event):
        text = event.message.message or ""
        if "proxyscrape" not in text.lower():
            return
        code = self.extract_code(text)
        if code:
            self.messages.put({"code": code, "date": event.message.date, "text": text})
            log.info("Code captured: %s", code)

    async def _history(self, limit=40):
        result = []
        async for message in self.client.iter_messages(GMAILBOT_USERNAME, limit=limit):
            text = message.message or ""
            if "proxyscrape" not in text.lower():
                continue
            code = self.extract_code(text)
            if code:
                result.append({"code": code, "date": message.date, "text": text})
        return result

    def _history_sync(self):
        future = asyncio.run_coroutine_threadsafe(self._history(), self.loop)
        return future.result(timeout=25)

    @staticmethod
    def _fresh(message, since):
        date = message["date"]
        if date.tzinfo is None:
            date = date.replace(tzinfo=datetime.timezone.utc)
        return date >= since - datetime.timedelta(seconds=15)

    def wait_for_code(self, email, since, on_resend=None):
        started = time.time()
        resent = False

        def acceptable(message):
            return (
                self._fresh(message, since)
                and message["code"] not in self.used_codes
                and (
                    email.lower() in message["text"].lower()
                    or "proxyscrape" in message["text"].lower()
                )
            )

        while time.time() - started < CODE_WAIT_SECONDS:
            try:
                message = self.messages.get(timeout=5)
                if acceptable(message):
                    self.used_codes.add(message["code"])
                    return message["code"]
            except queue.Empty:
                pass

            if on_resend and not resent and time.time() - started > 75:
                try:
                    log.info("Requesting a new verification code...")
                    on_resend()
                    resent = True
                except Exception as e:
                    log.warning("Could not resend verification code: %s", e)

            if int(time.time() - started) % 20 < 6:
                try:
                    for message in self._history_sync():
                        if acceptable(message):
                            self.used_codes.add(message["code"])
                            return message["code"]
                except Exception:
                    pass

        raise TimeoutError(f"Verification code for {email} was not received in time")


# ============================================================
#  ANTI-CAPTCHA
# ============================================================

def solve_turnstile():
    response = requests.post(
        "https://api.anti-captcha.com/createTask",
        json={
            "clientKey": ANTI_CAPTCHA_KEY,
            "task": {
                "type": "TurnstileTaskProxyless",
                "websiteURL": SIGNUP_URL,
                "websiteKey": TURNSTILE_SITEKEY
            }
        },
        timeout=30
    )
    response.raise_for_status()
    data = response.json()
    if data.get("errorId"):
        raise RuntimeError(f"Anti-captcha createTask: {data}")

    task_id = data["taskId"]

    for _ in range(45):
        time.sleep(4)
        response = requests.post(
            "https://api.anti-captcha.com/getTaskResult",
            json={"clientKey": ANTI_CAPTCHA_KEY, "taskId": task_id},
            timeout=30
        )
        response.raise_for_status()
        data = response.json()
        if data.get("status") == "ready":
            return data["solution"]["token"]
        if data.get("errorId"):
            raise RuntimeError(f"Anti-captcha getTaskResult: {data}")

    raise TimeoutError("Anti-captcha Turnstile solving timed out")


# ============================================================
#  PROXYSCRAPE API
# ============================================================

class ProxyScrapeAPI:
    def __init__(self, session, token):
        self.session = session
        self.token = token

    def request(self, method, path, **kwargs):
        headers = kwargs.pop("headers", {})
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        headers.setdefault("Content-Type", "application/json")
        headers.setdefault("Origin", "https://dashboard.proxyscrape.com")
        headers.setdefault("Referer", "https://dashboard.proxyscrape.com/")
        kwargs.setdefault("timeout", (10, 50))

        response = self.session.request(method, API_BASE + path, headers=headers, **kwargs)
        if response.status_code >= 400:
            raise RuntimeError(
                f"{method} {path} -> HTTP {response.status_code}: {short(response.text)}"
            )
        return response

    def json(self, method, path, **kwargs):
        response = self.request(method, path, **kwargs)
        try:
            data = response.json()
        except Exception:
            raise RuntimeError(f"Invalid JSON from {path}: {short(response.text)}")
        if isinstance(data, dict) and data.get("success") is False:
            raise RuntimeError(data.get("message") or data.get("error") or str(data))
        return data


# ============================================================
#  PAGE HELPERS
# ============================================================

def dismiss_cookie_banner(page):
    for selector in (
        "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
        "#CybotCookiebotDialogBodyButtonAccept",
        "#CybotCookiebotDialogBodyButtonDecline",
    ):
        try:
            locator = page.locator(selector)
            if locator.count() and locator.first.is_visible():
                locator.first.click(timeout=3000)
                page.wait_for_timeout(400)
                return True
        except Exception:
            continue
    return False


def click_turnstile_widget(page):
    try:
        frame = page.frame_locator("iframe[src*='challenges.cloudflare.com']").first
        frame.locator("body").click(timeout=2500, force=True)
        return True
    except Exception:
        return False


def wait_for_token(page, timeout=WIDGET_WAIT_SECONDS):
    try:
        page.wait_for_function(
            """() => {
                const input = document.querySelector('input[name="cf-turnstile-response"]');
                return !!(input && input.value && input.value.length > 20);
            }""",
            timeout=timeout * 1000
        )
        return True
    except PlaywrightTimeoutError:
        return False


def push_token_into_react(page, token):
    return page.evaluate(
        """(token) => {
            let input = document.querySelector('input[name="cf-turnstile-response"]');
            if (!input) {
                input = document.createElement('input');
                input.type = 'hidden';
                input.name = 'cf-turnstile-response';
                const form = document.querySelector('form');
                if (form) form.appendChild(input);
            }
            input.value = token;
            input.dispatchEvent(new Event('input', {bubbles: true}));
            input.dispatchEvent(new Event('change', {bubbles: true}));
            if (typeof window.__tsCallback === 'function') {
                try {
                    window.__tsCallback(token);
                    return 'callback';
                } catch (e) {
                    return 'callback-error:' + e.message;
                }
            }
            return 'no-callback';
        }""",
        token
    )


def detect_blocked_country(page):
    try:
        body = page.locator("body").inner_text(timeout=4000)
    except Exception:
        return False
    return "Service Not Available" in body


def goto_signup(page):
    for attempt in (1, 2):
        try:
            page.goto(SIGNUP_URL, wait_until="commit", timeout=60000)
            page.wait_for_selector("input[type='email']", timeout=45000)
            return
        except PlaywrightTimeoutError:
            if attempt == 2:
                raise
            log.info("Sign-up page slow, reloading once")
            page.wait_for_timeout(2500)


# ============================================================
#  ACCOUNT CREATION
# ============================================================

def random_email():
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(12)) + "@v2rei.surf"


def random_password():
    body = "".join(
        secrets.choice(string.ascii_letters + string.digits + "!@#$%^&*")
        for _ in range(13)
    )
    return body + "A1!"


def debug_page(page, email):
    if not page:
        return
    try:
        path = ERRORS_DIR / f"{email.replace('@', '_')}-{int(time.time())}.png"
        page.screenshot(path=str(path), full_page=True)
        log.info("Debug screenshot saved: %s", path)
    except Exception:
        pass


def create_account_sync(device, proxy, gmail):
    email = random_email()
    password = random_password()
    session = make_session(proxy)

    require_proxy(proxy)
    info = probe_ip(session)
    if info.get("timezone"):
        device["timezone"] = info["timezone"]

    log.info(
        "Creating %s via %s on %s",
        email, proxy.label if proxy else "direct", device["name"]
    )

    browser = None
    page = None

    try:
        with sync_playwright() as p:
            launch_kwargs = dict(
                headless=HEADLESS,
                proxy=proxy.playwright() if proxy else None,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                    "--no-first-run",
                    "--no-default-browser-check"
                ]
            )
            try:
                browser = p.chromium.launch(channel="chromium", **launch_kwargs)
            except Exception:
                browser = p.chromium.launch(**launch_kwargs)

            context = browser.new_context(
                user_agent=device["ua"],
                viewport={"width": device["width"], "height": device["height"]},
                screen={"width": device["width"], "height": device["height"]},
                device_scale_factor=device["dsf"],
                is_mobile=device["mobile"],
                has_touch=device["mobile"],
                locale=device["locale"],
                timezone_id=device["timezone"],
                color_scheme=device["color_scheme"],
                ignore_https_errors=True,
                extra_http_headers={"Accept-Language": device["locale"] + ",en;q=0.9"}
            )
            context.add_init_script(script=TURNSTILE_HOOK_JS)
            context.add_init_script(script=build_stealth_script(device))

            page = context.new_page()
            page.set_default_timeout(45000)

            try:
                goto_signup(page)
            except PlaywrightTimeoutError as error:
                if detect_blocked_country(page):
                    raise BlockedCountryError(
                        f"Geo-blocked page on {proxy.label if proxy else 'direct'}"
                    )
                raise ProxyTunnelError(f"sign-up page never loaded: {short(error, 200)}")
            except Exception as error:
                if detect_blocked_country(page):
                    raise BlockedCountryError(
                        f"Geo-blocked page on {proxy.label if proxy else 'direct'}"
                    )
                raise ProxyTunnelError(f"sign-up navigation failed: {short(error, 200)}")

            dismiss_cookie_banner(page)

            page.locator("input[type='email']").click()
            page.locator("input[type='email']").type(email, delay=random.randint(35, 85))

            page.locator("#auth-login-v2-password").click()
            page.locator("#auth-login-v2-password").type(password, delay=random.randint(30, 75))

            page.locator("#auth-login-v2-confirm-password").click()
            page.locator("#auth-login-v2-confirm-password").type(password, delay=random.randint(30, 75))

            page.locator("input[type='checkbox']").first.check(force=True)
            page.wait_for_timeout(random.randint(300, 700))

            continue_button = page.get_by_role("button", name="Continue", exact=True)

            log.info("Waiting for Turnstile widget...")
            click_turnstile_widget(page)

            if wait_for_token(page):
                log.info("Widget solved on its own")
            else:
                log.info("Widget idle, solving with anti-captcha...")
                click_turnstile_widget(page)
                token = solve_turnstile()
                outcome = push_token_into_react(page, token)
                log.info("Token injected (%s)", outcome)
                if outcome.startswith("no-callback"):
                    raise ChallengeError("Turnstile callback was not captured")

            try:
                page.wait_for_function(
                    """() => {
                        const button = [...document.querySelectorAll('button')]
                            .find(b => b.textContent.trim() === 'Continue');
                        return button && !button.disabled;
                    }""",
                    timeout=20000
                )
            except PlaywrightTimeoutError:
                raise ChallengeError("Continue button stayed disabled after token injection")

            register_started = datetime.datetime.now(datetime.timezone.utc)

            with page.expect_response(
                lambda r: "/v4/account/auth/register" in r.url and r.request.method == "POST",
                timeout=90000
            ) as response_info:
                continue_button.click()

            response = response_info.value

            if (response.headers.get("cf-mitigated") or "").lower() == "challenge":
                raise ChallengeError("Register request hit a Cloudflare challenge")

            try:
                payload = response.json()
            except Exception:
                raise RuntimeError(f"Registration failed: {short(response.text())}")

            if not payload.get("access_token"):
                raise RuntimeError(f"Registration response: {short(payload)}")

            access_token = payload["access_token"]
            api = ProxyScrapeAPI(session, access_token)

            try:
                page.wait_for_url("**/verify**", timeout=30000)
            except PlaywrightTimeoutError:
                page.goto(VERIFY_URL, wait_until="domcontentloaded")

            page.wait_for_selector("input[placeholder='Verification code']", timeout=45000)
            dismiss_cookie_banner(page)

            def resend():
                api.json("POST", "/v4/account/reset-verification-code", json={})

            log.info("Waiting for verification code for %s...", email)
            code = gmail.wait_for_code(email, register_started, on_resend=resend)
            log.info("Verification code received: %s", code)

            page.locator("input[placeholder='Verification code']").fill(code)
            page.wait_for_timeout(random.randint(400, 1000))

            with page.expect_response(
                lambda r: "/v4/account/verify-email" in r.url and r.request.method == "POST",
                timeout=45000
            ) as verify_info:
                page.get_by_role("button", name="Verify email", exact=True).click(force=True)

            try:
                verify_payload = verify_info.value.json()
            except Exception:
                raise RuntimeError("Verification response was not valid JSON")
            if not verify_payload.get("success"):
                raise RuntimeError(f"Email verification failed: {short(verify_payload)}")

            api.json("POST", "/v4/account/onboarding", json={"mode": "skipped"})

            eligibility = api.json("GET", "/v4/account/premium/trial-eligibility")
            account_id = eligibility.get("account_id")

            if eligibility.get("claimed"):
                summary = api.json("GET", "/v4/account/accounts-summary")
                accounts = summary.get("data", {}).get("accounts", [])
                if accounts:
                    account_id = accounts[-1]["id"]
            else:
                claim = api.json("POST", "/v4/account/premium/claim-trial", json={})
                account_id = claim.get("account_id") or account_id

            if not account_id:
                raise RuntimeError("Premium trial claimed but no service ID returned")

            overview = api.json("GET", f"/v4/account/{account_id}/services/overview")

            files, counts = {}, {}
            for protocol in ("http", "socks"):
                content, line_count = download_proxy_list(api, account_id, protocol, overview)
                folder = DOWNLOADS_DIR / account_id
                folder.mkdir(exist_ok=True)
                file_path = folder / f"proxyscrape_premium_{protocol}_proxies.txt"
                file_path.write_text(content, encoding="utf-8")
                files[protocol] = str(file_path)
                counts[protocol] = line_count

            result = {
                "email": email,
                "password": password,
                "access_token": access_token,
                "account_id": account_id,
                "device_name": device["name"],
                "proxy_label": proxy.label if proxy else "direct",
                "public_ip": info.get("ip"),
                "files": files,
                "counts": counts,
                "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat()
            }

            with ACCOUNTS_FILE.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(result, ensure_ascii=False) + "\n")

            return result

    except Exception:
        debug_page(page, email)
        raise
    finally:
        try:
            if browser:
                browser.close()
        except Exception:
            pass
        session.close()


def download_proxy_list(api, account_id, protocol, overview):
    response = api.request(
        "GET",
        f"/v4/account/{account_id}/datacenter_shared/proxy-list",
        params={"type": "getproxies", "protocol": protocol}
    )

    text = response.text.strip()
    if not text:
        raise RuntimeError(f"Empty {protocol} proxy list")

    rows = None
    if text.startswith("{") or text.startswith("["):
        try:
            data = response.json()
            rows = data.get("data") if isinstance(data, dict) else data
        except Exception:
            rows = None

    if rows is None:
        if "html" not in response.headers.get("content-type", "").lower():
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            return text + ("\n" if not text.endswith("\n") else ""), len(lines)
        rows = []

    service = overview.get("data", {}).get("services", {}).get("datacenter_shared", {})
    username = service.get("proxy_username") or ""
    password = service.get("proxy_password") or ""
    scheme = "http" if protocol == "http" else "socks5"

    output = []
    for row in rows:
        hostport = row[0] if isinstance(row, list) else row
        if not hostport:
            continue
        if "://" in hostport or "@" in hostport:
            output.append(hostport)
        else:
            output.append(f"{scheme}://{username}:{password}@{hostport}")

    if not output:
        raise RuntimeError(f"No proxies found in {protocol} list")

    return "\n".join(output) + "\n", len(output)


# ============================================================
#  MAIN LOOP
# ============================================================

async def run():
    reporter = TelegramReporter()
    harvester = ProxyHarvester()
    devices = DeviceDeck()
    gmail = GmailMonitor()

    harvester.seed()
    await gmail.start()

    alive, pending = harvester.counts()
    reporter.notify(
        "🚀 ProxyScrape bot started\n"
        f"Target: {ACCOUNTS_PER_HOUR} accounts/hour\n"
        f"Sources: {len(PROXY_SOURCES)}\n"
        f"Seeded: {alive} live / {pending} pending\n"
        f"Headless: {HEADLESS}"
    )

    await asyncio.to_thread(harvester.refill, MIN_POOL_SIZE, True)

    stats = {"ok": 0, "fail": 0, "tunnel": 0, "challenge": 0}
    stalls = 0

    while True:
        result = None
        attempts_left = MAX_ATTEMPTS_PER_ACCOUNT
        swaps_left = MAX_PROXY_SWAPS

        while attempts_left > 0 and result is None and swaps_left > 0:
            if len(harvester) < MIN_POOL_SIZE:
                await asyncio.to_thread(harvester.refill, MIN_POOL_SIZE)

            proxy = harvester.acquire()

            if proxy is None and not ALLOW_DIRECT_FALLBACK:
                stalls += 1
                reporter.notify(f"⏳ No live proxy (stall {stalls}) — harvesting more")
                await asyncio.to_thread(harvester.refill, MIN_POOL_SIZE, True)
                await asyncio.sleep(15 if stalls < 6 else 120)
                if stalls >= 6:
                    stalls = 0
                continue

            stalls = 0
            device = devices.next()

            try:
                result = await asyncio.to_thread(create_account_sync, device, proxy, gmail)
                harvester.mark_good(proxy)
                stats["ok"] += 1
                await reporter.finished(result, stats)

            except ProxyTunnelError as error:
                harvester.mark_bad(proxy)
                stats["tunnel"] += 1
                swaps_left -= 1
                log.warning("Proxy unusable, swapping: %s", error)
                await asyncio.sleep(random.uniform(1, 3))

            except BlockedCountryError as error:
                harvester.mark_bad(proxy)
                swaps_left -= 1
                log.warning("Geo-blocked, swapping: %s", error)
                await asyncio.sleep(random.uniform(1, 3))

            except ChallengeError as error:
                harvester.mark_bad(proxy)
                stats["challenge"] += 1
                swaps_left -= 1
                log.warning("Challenge failure, swapping: %s", error)
                await asyncio.sleep(random.uniform(2, 5))

            except Exception as error:
                attempts_left -= 1
                stats["fail"] += 1
                if is_proxy_failure(error):
                    harvester.mark_bad(proxy)
                reporter.notify(
                    f"❌ Attempt failed ({attempts_left} left)\n"
                    f"Device: {device['name']}\n"
                    f"Proxy: {proxy.label if proxy else 'direct'}\n"
                    f"Error: {short(error, 800)}"
                )
                await asyncio.sleep(random.uniform(5, 15))

        if result is None:
            reporter.notify("⚠️ Account skipped after all attempts failed")

        gap = random.uniform(MIN_GAP_SECONDS, MAX_GAP_SECONDS)
        if len(harvester) < 3:
            gap = 90
        reporter.notify(
            f"⏱ Next account in ~{int(gap // 60)}m {int(gap % 60)}s\n"
            f"Created: {stats['ok']} | Failed: {stats['fail']} | "
            f"Dead: {stats['tunnel']} | Challenged: {stats['challenge']}\n"
            f"Pool: {len(harvester)}"
        )
        await asyncio.sleep(gap)


def main():
    if TG_API_ID == 123456 or TG_API_HASH == "0123456789abcdef0123456789abcdef":
        log.warning("Set TG_API_ID and TG_API_HASH before running")

    while True:
        try:
            asyncio.run(run())
        except KeyboardInterrupt:
            log.info("Stopped by user")
            break
        except Exception as e:
            log.exception("Fatal loop error: %s", e)
            time.sleep(60)


if __name__ == "__main__":
    main()