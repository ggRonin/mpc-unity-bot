"""Проход Vercel Security Checkpoint (страница «We're verifying your browser», HTTP 429/403,
x-vercel-mitigated: challenge, в браузере «Code 21») запросами, без браузера.

Самодостаточная копия решателя из общей библиотеки bypass — здесь, чтобы globalmpc не зависел от
установки bypass. Браузер проходит проверку в Web Worker: грузит challenge.vN.wasm, считает proof-of-work,
просит страницу выполнить пробы (WebGL, холст, признаки автоматизации, экран, часовой пояс) и шлёт решение
POST-ом; ответ ставит куку _vcrcs, с которой сайт пускает запросы этого IP и «браузера».

Мы делаем то же: скрипт и wasm берём той же сессией (прокси, отпечаток), исполняем в Node (vercel_solver.js:
воркер в vm, пробы — в окне Chrome из cap_env.js, WebGL и холст — снимок настоящего Chromium из
vercel_machine.json) и отправляем решение той же сессией. Нужен Node >= 22.13 в PATH.

Чтобы кука _vcrcs держалась, во всех запросах сессии должен быть один и тот же User-Agent — поэтому сессия
у нас постоянный Windows-Chrome (persona ниже), а снимок «компьютера» в решателе — тоже Windows.

Безопасность: скрипт проверки и пробы — чужой код, а vm в Node не песочница. Node запускается с --permission
(читать можно только cap_env.js и vercel_machine.json) и с пустым окружением.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

_DIR = Path(__file__).resolve().parent
SOLVER_JS = _DIR / "vercel_solver.js"
ENV_JS = _DIR / "cap_env.js"
MACHINE_JSON = _DIR / "vercel_machine.json"

CHALLENGE_PATH = "/.well-known/vercel/security/request-challenge"
STATIC = "/.well-known/vercel/security/static/challenge.v{version}.{ext}"
COOKIE = "_vcrcs"
PAGE_MARKER = b"Vercel Security Checkpoint"
ASSET_TTL = 3600.0   # скрипт и wasm проверки кэшируем на час: они общие для всех посетителей деплоя


class VercelError(Exception):
    pass


# ── персона: постоянный Windows-Chrome аккаунта ──────────────────────────────
_GREASE_CHARS = " (:-./);=?_"
_GREASE_VERSIONS = ("8", "99", "24")
_GREASE_ORDERS = ((0, 1, 2), (0, 2, 1), (1, 0, 2), (1, 2, 0), (2, 0, 1), (2, 1, 0))
_LANGS = ("en-US,en;q=0.9", "en-US,en;q=0.9", "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
          "uk-UA,uk;q=0.9,ru;q=0.8,en-US;q=0.7,en;q=0.6", "en-GB,en-US;q=0.9,en;q=0.8")


def chrome_major() -> int:
    """Самый новый Chrome-профиль установленного curl_cffi (его же шлёт impersonate='chrome')."""
    try:
        from curl_cffi.requests import BrowserType
        majors = [int(m.group(1)) for b in BrowserType
                  if (m := re.fullmatch(r"chrome(\d+)a?", b.value))]
        if majors:
            return max(majors)
    except Exception:
        pass
    return 154


def _brands(major: int) -> list[tuple[str, str]]:
    """Бренды sec-ch-ua / navigator.userAgentData.brands в порядке и с GREASE, как их выводит Chrome."""
    grease = f"Not{_GREASE_CHARS[major % 11]}A{_GREASE_CHARS[(major + 1) % 11]}Brand"
    slots: list = [None] * 3
    items = ((grease, _GREASE_VERSIONS[major % 3]), ("Chromium", str(major)), ("Google Chrome", str(major)))
    for pos, item in zip(_GREASE_ORDERS[major % 6], items):
        slots[pos] = item
    return slots


@dataclass(frozen=True)
class Persona:
    major: int
    language: str = "en-US,en;q=0.9"

    @property
    def user_agent(self) -> str:
        return (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                f"Chrome/{self.major}.0.0.0 Safari/537.36")

    @property
    def brands(self) -> list[tuple[str, str]]:
        return _brands(self.major)

    @property
    def sec_ch_ua(self) -> str:
        return ", ".join(f'"{b}";v="{v}"' for b, v in self.brands)

    @property
    def languages(self) -> list[str]:
        return [p.split(";")[0].strip() for p in self.language.split(",") if p.strip()]

    def identity(self) -> dict[str, str]:
        """Заголовки браузера, одинаковые во всех запросах сессии."""
        return {"sec-ch-ua": self.sec_ch_ua, "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": '"Windows"',
                "user-agent": self.user_agent, "accept-language": self.language}


def persona(address: str, major: int | None = None) -> Persona:
    """Постоянный Windows-Chrome аккаунта (один и тот же при каждом запуске). Версия — под TLS curl_cffi."""
    r = hashlib.sha256(f"persona:{(address or '').lower()}".encode()).digest()
    return Persona(major=major or chrome_major(), language=_LANGS[r[0] % len(_LANGS)])


# ── «компьютер» аккаунта: экран и железо, постоянные ─────────────────────────
_SCREENS = ((1920, 1080, 1), (1920, 1080, 1), (1920, 1080, 1.25), (2560, 1440, 1), (1366, 768, 1),
            (1536, 864, 1.25), (1440, 900, 1), (1600, 900, 1), (1920, 1200, 1), (2560, 1440, 1.25))
_CORES = (4, 6, 8, 8, 12, 12, 16, 16, 20, 24)
_MEMORY = (8, 8, 16, 16, 32)


def machine(key: str) -> dict:
    h = hashlib.sha256(f"vercel-machine:{(key or '').lower()}".encode()).digest()
    w, hgt, dpr = _SCREENS[h[0] % len(_SCREENS)]
    cw, ch = round(w / dpr), round(hgt / dpr)
    taskbar = 48 if h[1] % 3 else 40
    inner = [cw, ch - taskbar - (87 + h[2] % 3 * 4)]
    return {"screen": [cw, ch], "avail": [cw, ch - taskbar], "outer": [cw, ch - taskbar], "inner": inner,
            "dpr": dpr, "hardwareConcurrency": _CORES[h[3] % len(_CORES)], "deviceMemory": _MEMORY[h[4] % len(_MEMORY)]}


# ── GPU аккаунта: пул реальных Windows-ANGLE/D3D11 отпечатков, по одному на адрес ─────────────────────
# Параметры MAX_* у этих GPU в Chrome/ANGLE одинаковы — различаются только unmasked vendor/renderer (а в
# настоящем браузере ещё и canvas). Выбор по адресу не даёт отгруженному в репозиторий отпечатку быть
# единой общей «подписью», при этом каждое значение остаётся реальным согласованным профилем.
_GPUS = (
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics (0x00009A68) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics (0x00009A49) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics 630 (0x00003E9B) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1650 (0x00001F82) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 (0x00002503) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1060 6GB (0x00001C03) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon(TM) Graphics (0x0000164C) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (AMD)", "ANGLE (AMD, Radeon RX 580 Series (0x000067DF) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
)

try:
    _BASE_MACHINE = json.loads(MACHINE_JSON.read_text(encoding="utf-8"))
except (OSError, ValueError):
    _BASE_MACHINE = {"webgl": {}, "canvas": None}


def gpu_webgl(key: str) -> dict:
    """WebGL аккаунта: базовый снимок с unmasked vendor/renderer, выбранными по адресу из пула."""
    h = hashlib.sha256(f"vercel-gpu:{(key or '').lower()}".encode()).digest()
    vendor, renderer = _GPUS[h[0] % len(_GPUS)]
    w = dict(_BASE_MACHINE.get("webgl") or {})
    w["UNMASKED_VENDOR_WEBGL"] = vendor
    w["UNMASKED_RENDERER_WEBGL"] = renderer
    return w


def env_for(p: Persona, key: str) -> dict:
    """Окружение решателя: navigator — как заголовки сессии; экран/железо и GPU — постоянные у аккаунта
    (GPU выбирается по адресу из пула и перекрывает значения из vercel_machine.json)."""
    w = gpu_webgl(key)
    return {"userAgent": p.user_agent, "brands": [list(b) for b in p.brands], "platform": "Win32",
            "uaPlatform": "Windows", "language": p.languages[0] if p.languages else "en-US",
            "languages": p.languages, "webgl": w, "webglVendor": w.get("VENDOR", "WebKit"),
            "webglRenderer": w.get("RENDERER", "WebKit WebGL"), **machine(key)}


# ── диагностика и разбор ─────────────────────────────────────────────────────
def is_challenge(status: int, headers: dict, body: bytes = b"") -> bool:
    if (headers.get("x-vercel-mitigated") or "").lower() == "challenge":
        return True
    return status in (403, 429) and PAGE_MARKER in (body or b"")[:20000]


@dataclass
class Challenge:
    token: str
    version: str


@dataclass
class Solution:
    url: str
    headers: dict
    body: bytes
    bad_info: str = ""


def parse(headers: dict, body: bytes = b"") -> Challenge:
    token = headers.get("x-vercel-challenge-token") or ""
    if not token:
        text = (body or b"")[:200000].decode("utf-8", errors="replace")
        m = re.search(r"`(\d+\.\d{9,}\.\d+\.[A-Za-z0-9+/=]+\.[0-9a-f]{16,})`", text)
        token = m.group(1) if m else ""
    if not token:
        raise VercelError("в ответе нет x-vercel-challenge-token")
    m = re.search(r"\.v(\d+)\.min\.js", (body or b"")[:200000].decode("utf-8", errors="replace"))
    return Challenge(token, m.group(1) if m else (token.split(".")[0] or "2"))


def asset_url(base_url: str, version: str, ext: str) -> str:
    u = urlparse(base_url)
    return f"{u.scheme}://{u.netloc}" + STATIC.format(version=version, ext=ext)


# ── запуск Node-решателя ─────────────────────────────────────────────────────
def _sandbox_env() -> dict:
    env = {}
    if os.name == "nt" and os.environ.get("SYSTEMROOT"):
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return env


def _node_cmd(node_path: str) -> list[str]:
    node = shutil.which(node_path) or node_path
    return [node, "--permission", f"--allow-fs-read={ENV_JS}", f"--allow-fs-read={MACHINE_JSON}", str(SOLVER_JS)]


def solve_sync(ch: Challenge, script: bytes, wasm: bytes, href: str, env: dict, *,
               node_path: str = "node", timeout: float = 60.0) -> Solution:
    payload = json.dumps({"token": ch.token, "version": ch.version,
                          "script": script.decode("utf-8", errors="replace"),
                          "wasm": base64.b64encode(wasm).decode(), "href": href, "env": env}).encode()
    try:
        p = subprocess.run(_node_cmd(node_path), input=payload, env=_sandbox_env(),
                           capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise VercelError(f"vercel_solver.js: таймаут {int(timeout)}s") from e
    except (FileNotFoundError, OSError) as e:
        raise VercelError(f"не удалось запустить node: {e}") from e
    if p.returncode != 0:
        msg = p.stderr.decode(errors="replace").strip()
        if "bad option" in msg and "--permission" in msg:
            raise VercelError("нужен Node >= 22.13: решатель запускается только с --permission")
        raise VercelError(f"vercel_solver.js: {msg[-400:] or p.returncode}")
    try:
        o = json.loads(p.stdout)
        sol = Solution(o["url"], dict(o["headers"]), base64.b64decode(o["body"]), o.get("badInfo") or "")
    except (ValueError, KeyError, TypeError) as e:
        raise VercelError(f"vercel_solver.js: не-JSON: {p.stdout[:120]!r}") from e
    if not sol.url.startswith("/") or "x-vercel-challenge-solution" not in sol.headers:
        raise VercelError(f"vercel_solver.js: неожиданный запрос решения {sol.url!r}")
    if sol.bad_info:
        raise VercelError(f"окружение решателя не прошло проверку воркера (badInfo {sol.bad_info})")
    return sol


def post_headers(base_url: str, version: str, sol: Solution) -> dict:
    u = urlparse(base_url)
    return {**sol.headers, "accept": "*/*", "origin": f"{u.scheme}://{u.netloc}",
            "referer": asset_url(base_url, version, "min.js"), "sec-fetch-site": "same-origin",
            "sec-fetch-mode": "cors", "sec-fetch-dest": "empty", "priority": "u=1, i"}


# ── проход на сессии curl_cffi ───────────────────────────────────────────────
@dataclass
class _Assets:
    script: bytes
    wasm: bytes
    at: float = field(default_factory=time.time)


_assets: dict[str, _Assets] = {}


def _fetch_assets(session, base: str, version: str, page: str, extra: dict) -> _Assets:
    js_url, wasm_url = asset_url(base, version, "min.js"), asset_url(base, version, "wasm")
    hit = _assets.get(js_url)
    if hit is not None and time.time() - hit.at < ASSET_TTL:
        return hit
    r = session.get(js_url, headers={**extra, "accept": "*/*", "referer": page, "sec-fetch-site": "same-origin",
                                     "sec-fetch-mode": "same-origin", "sec-fetch-dest": "worker"})
    if r.status_code != 200 or not r.content:
        raise VercelError(f"challenge.v{version}.min.js: HTTP {r.status_code}")
    w = session.get(wasm_url, headers={**extra, "accept": "*/*", "referer": js_url, "sec-fetch-site": "same-origin",
                                       "sec-fetch-mode": "cors", "sec-fetch-dest": "empty"})
    if w.status_code != 200 or w.content[:4] != b"\0asm":
        raise VercelError(f"challenge.v{version}.wasm: HTTP {w.status_code}, не WebAssembly")
    assets = _assets[js_url] = _Assets(r.content, w.content)
    return assets


def pass_sync(session, base_url: str, p: Persona, key: str, status: int, headers: dict, body: bytes, *,
              page: str | None = None, node_path: str = "node", timeout: float = 60.0) -> bool:
    """Пройти проверку на сессии curl_cffi. True — сервер поставил куку _vcrcs; иначе VercelError.

    session — curl_cffi requests.Session (её же UA носит кука _vcrcs); p — персона аккаунта; key — ключ
    для «компьютера» (адрес). status/headers/body — ответ-челлендж (headers в нижнем регистре)."""
    if not is_challenge(status, headers, body):
        return True
    ch = parse(headers, body)
    u = urlparse(base_url)
    base = f"{u.scheme}://{u.netloc}"
    page = page or base + "/"
    extra = {k: v for k, v in p.identity().items() if v is not None}
    assets = _fetch_assets(session, base, ch.version, page, extra)
    sol = solve_sync(ch, assets.script, assets.wasm, page, env_for(p, key), node_path=node_path, timeout=timeout)
    r = session.post(base + sol.url, data=sol.body, headers={**extra, **post_headers(base, ch.version, sol)})
    if r.status_code >= 400:
        raise VercelError(f"запрос решения: HTTP {r.status_code}")
    cookies = r.cookies.get_dict() if hasattr(r.cookies, "get_dict") else {}
    sess_cookies = session.cookies.get_dict() if hasattr(session.cookies, "get_dict") else {}
    if COOKIE not in cookies and COOKIE not in sess_cookies and COOKIE not in (r.headers.get("set-cookie") or ""):
        raise VercelError(f"сервер не поставил куку {COOKIE} (HTTP {r.status_code})")
    return True
