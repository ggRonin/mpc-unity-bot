"""Проход Vercel Security Checkpoint (страница «We're verifying your browser», Code 21) запросами.

Тонкая обёртка над встроенным решателем lib/vercel (самодостаточная копия логики из общей библиотеки
bypass, чтобы globalmpc ни от чего не зависел). Нужен Node.js >= 22.13 в PATH.

Чтобы кука _vcrcs держалась, во всех запросах сессии должен быть один и тот же User-Agent, поэтому сессия
у нас — постоянный Windows-Chrome той же версии, что TLS-отпечаток curl_cffi.
"""
import functools
import subprocess

from . import vercel
from .vercel import VercelError  # noqa: F401 — реэкспорт для lib/http.py

SITE = "https://app.globalmpc.tech"
PAGE = SITE + "/"


@functools.lru_cache(maxsize=1)
def ready() -> bool:
    """Есть всё для прохода: снимок машины и Node с --permission (>= 22.13). Проверяется один раз за запуск."""
    return unready_reason() is None


@functools.lru_cache(maxsize=1)
def unready_reason() -> str | None:
    """None, если решатель готов; иначе понятная причина, почему проход чекпойнта выключен."""
    if not vercel.MACHINE_JSON.exists():
        return (f"нет файла отпечатка {vercel.MACHINE_JSON.name} в lib/vercel/ "
                f"(обнови бота: он теперь идёт в комплекте)")
    try:
        r = subprocess.run(["node", "-v"], capture_output=True, timeout=20, text=True)
    except (OSError, subprocess.SubprocessError):
        return "не найден Node.js в PATH — поставь Node >= 22.13 с nodejs.org и перезапусти"
    ver = (r.stdout or r.stderr or "").strip() or "?"
    try:
        ok = subprocess.run(["node", "--permission", "-e", "0"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    if not ok:
        return f"Node {ver} слишком старый (нет --permission) — нужен Node >= 22.13"
    return None


def persona(address: str):
    """Постоянный Windows-Chrome аккаунта (версия — под TLS curl_cffi)."""
    return vercel.persona(address)


def identity(p) -> dict:
    """Заголовки, которые сессия обязана слать в КАЖДОМ запросе (UA, sec-ch-ua, платформа, язык)."""
    return p.identity()


def is_challenge(resp) -> bool:
    return vercel.is_challenge(resp.status_code, {k.lower(): v for k, v in resp.headers.items()}, resp.content)


def passed(session, p, address, resp) -> bool:
    """Пройти проверку на сессии curl_cffi (session). resp — ответ-челлендж. True — кука _vcrcs поставлена.

    Исключения (VercelError) пробрасываются наверх — их разбирает вызывающий код в lib/http.py."""
    headers = {k.lower(): v for k, v in resp.headers.items()}
    return vercel.pass_sync(session, SITE, p, address, resp.status_code, headers, resp.content, page=PAGE)
