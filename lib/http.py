"""Plain HTTP access to app.globalmpc.tech (registration, state reads, proxy checks).

Vercel's Security Checkpoint blocks most proxy IPs (HTTP 429 + challenge page, "Code 21" in a browser). A
blocked answer is retried a few times; a proxy that stays blocked is swapped for a working spare."""
import datetime as dt
import json
import os
import time
import uuid

from curl_cffi import requests

from . import accounts, fingerprint, net
from .log import ROOT, log

try:   # нет node — проход чекпойнта выключен, работает старая смена прокси
    from . import checkpoint
    from .checkpoint import VercelError
except Exception:
    checkpoint = None
    VercelError = Exception

SITE = 'https://app.globalmpc.tech'
HOST = 'app.globalmpc.tech'
CHROME_VERSION_FILE = os.path.join(ROOT, 'state', 'chrome_version.txt')
SESS_DIR = os.path.join(ROOT, 'state', 'sessions')
os.makedirs(SESS_DIR, exist_ok=True)


class Blocked(Exception):
    """The proxy is behind Vercel's Security Checkpoint."""


class SiteDown(Exception):
    """The site itself answers 5xx: the proxies are fine, there is nothing to do but wait."""


def chrome_version():
    try:
        with open(CHROME_VERSION_FILE, encoding='utf-8') as f:
            return f.read().strip()
    except Exception:
        return '158.0.7727.15'


def is_checkpoint(r):
    return r.status_code in (429, 403) and 'Security Checkpoint' in r.text[:4000]


def can_solve():
    """True when the bot can pass the checkpoint itself: the solver, Node >= 22.13 and the machine snapshot."""
    return checkpoint is not None and checkpoint.ready()


def proxy_state(proxy, tries=2):
    """What the site answers through the proxy: 'ok', 'challenge' (Vercel checkpoint), 'site_down' (the site
    itself answers 5xx: the proxy works) or 'dead' (no answer at all)."""
    px = 'http://' + proxy
    state = 'dead'
    for _ in range(tries):
        net.wait_online()
        try:
            r = requests.get(SITE + '/api/quiz/today', impersonate='chrome', timeout=25,
                             proxies={'http': px, 'https': px})
        except Exception:
            continue
        if is_checkpoint(r):
            return 'challenge'
        if r.status_code < 500:
            return 'ok'
        state = 'site_down'
        time.sleep(3)
    return state


CLEAN_TRIES = 15      # after a failed checkpoint: spares probed in search of one without it


def ensure_proxy(acc, max_spares=60, swap=False):
    """Keeps the account's proxy if it is usable, otherwise moves the account to a working spare.
    A proxy behind the checkpoint is usable only when the bot can pass it (can_solve).
    swap=True: the checkpoint was not passed through this proxy, so it is replaced without asking again; a spare
    without the checkpoint is preferred. Raises SiteDown when the site answers 5xx: no proxy is to blame."""
    solvable = can_solve()
    tail = acc.proxy.split('@')[-1]
    if swap:
        log(acc.tag, f'прокси …{tail}: проверка Vercel не пройдена — ищу замену')
    else:
        state = proxy_state(acc.proxy)
        if state == 'ok' or (state == 'challenge' and solvable):
            return True
        if state == 'site_down':
            raise SiteDown('сайт отвечает ошибкой 5xx')
        log(acc.tag, f'прокси …{tail} {"заблокирован Vercel" if state == "challenge" else "не отвечает"} — ищу замену')
    fallback = None
    for i, cand in enumerate(accounts.spare_candidates()[:max_spares]):
        if fallback and i >= CLEAN_TRIES:
            break
        state = proxy_state(cand, tries=1)
        if state == 'site_down':
            raise SiteDown('сайт отвечает ошибкой 5xx')
        if state == 'ok' or (state == 'challenge' and solvable and not swap):
            accounts.replace_proxy(acc, cand)
            return True
        if state == 'challenge' and solvable:
            fallback = fallback or cand
            continue
        accounts.mark_bad(cand)
    if fallback:
        accounts.replace_proxy(acc, fallback)
        return True
    log(acc.tag, 'рабочих запасных прокси не нашлось')
    return False


def siwe_message(address, nonce, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)

    def iso(t):
        return t.strftime('%Y-%m-%dT%H:%M:%S.') + f'{t.microsecond // 1000:03d}Z'
    return (f'https://{HOST} wants you to sign in with your Ethereum account:\n{address}\n\nMPC Unity sign-in\n\n'
            f'URI: {SITE}\nVersion: 1\nChain ID: 56\nNonce: {nonce}\nIssued At: {iso(now)}\n'
            f'Expiration Time: {iso(now + dt.timedelta(minutes=5))}')


class Client:
    def __init__(self, acc):
        self.acc = acc
        self.fp = fingerprint.profile(acc.address, chrome_version())
        self.cid = 'web-' + str(uuid.uuid5(uuid.NAMESPACE_URL, 'gmpc-cid:' + acc.address.lower()))
        # постоянный Windows-Chrome аккаунта (под TLS curl_cffi): его UA держит кука _vcrcs чекпойнта
        self.persona = checkpoint.persona(acc.address) if checkpoint else None
        self._new_session()

    def _new_session(self):
        px = 'http://' + self.acc.proxy
        # curl_cffi's Chrome TLS/HTTP2 fingerprint, with a matching Windows-Chrome User-Agent (same major as the
        # fingerprint, so TLS and UA agree) so every request of the session looks like one browser — the Vercel
        # checkpoint cookie (_vcrcs) is bound to that UA, and the challenge solver uses the same Windows identity
        self.s = requests.Session(impersonate='chrome', timeout=30, proxies={'http': px, 'https': px})
        self.s.headers.update({'origin': SITE, 'referer': SITE + '/?view=dig'})
        if self.persona is not None:
            self.s.headers.update(checkpoint.identity(self.persona))   # UA, sec-ch-ua, platform, accept-language
        else:
            self.s.headers['accept-language'] = 'ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7'
        self._load_cookies()

    def _cookie_file(self):
        return os.path.join(SESS_DIR, self.acc.address.lower() + '.json')

    def _load_cookies(self):
        try:
            with open(self._cookie_file(), encoding='utf-8') as f:
                for k, v in json.load(f).items():
                    self.s.cookies.set(k, v, domain=HOST)
        except Exception:
            pass

    def _save_cookies(self):
        d = {c.name: c.value for c in self.s.cookies.jar if 'globalmpc' in (c.domain or '')}
        with open(self._cookie_file(), 'w', encoding='utf-8') as f:
            json.dump(d, f)

    def _drop_cookie(self, name):
        """Removes every copy of a cookie from the jar. The sign-in session cookie __Host-mpc_session carries
        the nonce and is set host-only by the server; a stale copy reloaded from disk (with a domain) collides
        with the fresh one, and the server then reads the old session (message_invalid / nonce_missing)."""
        jar = self.s.cookies.jar
        for ck in list(jar):
            if ck.name == name:
                try:
                    jar.clear(ck.domain, ck.path, ck.name)
                except KeyError:
                    pass

    def req(self, method, path, body=None, tries=5, headers=None):
        h = {'content-type': 'application/json', 'x-mpc-cid': self.cid, 'accept': '*/*',
             'sec-fetch-site': 'same-origin', 'sec-fetch-mode': 'cors', 'sec-fetch-dest': 'empty'}
        if headers:
            h.update(headers)
        blocked = 0
        last = None
        solved = False
        for attempt in range(tries):
            net.wait_online()
            try:
                r = self.s.request(method, SITE + path, headers=h,
                                   data=None if body is None else json.dumps(body))
            except Exception as e:
                last = e
                time.sleep(2 + attempt * 2)
                continue
            if is_checkpoint(r):
                # сперва пробуем пройти проверку этой же сессией; не вышло — как раньше, в блок/смену прокси
                if checkpoint is not None and not solved and self._pass_checkpoint(r):
                    solved = True
                    continue
                blocked += 1
                time.sleep(2 + attempt * 2)
                continue
            self._save_cookies()
            return r
        if blocked >= max(2, tries - 1):
            raise Blocked(path)
        raise RuntimeError(f'{method} {path}: {last}')

    def _pass_checkpoint(self, resp):
        """Пройти Vercel Security Checkpoint на текущей сессии. True — кука _vcrcs поставлена, можно повторять
        запрос. Решатель и UA сессии — один и тот же Windows-Chrome. При неудаче возвращает False (дальше
        сработает прежняя логика: блок и смена прокси)."""
        if self.persona is None:
            return False
        try:
            if checkpoint.passed(self.s, self.persona, self.acc.address, resp):
                log(self.acc.tag, 'Vercel checkpoint пройден (кука _vcrcs получена)')
                self._save_cookies()
                return True
        except VercelError as e:
            log(self.acc.tag, f'чекпойнт не пройден: {str(e)[:150]}')
        except Exception as e:
            log(self.acc.tag, f'чекпойнт: ошибка {type(e).__name__}: {str(e)[:120]}')
        return False

    def json(self, method, path, body=None, **kw):
        r = self.req(method, path, body, **kw)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, {'raw': r.text[:300]}

    def login(self, force=False):
        if not force:
            st, d = self.json('GET', '/api/auth/session')
            if st == 200 and (d.get('address') or '').lower() == self.acc.address.lower():
                return True
        # the persisted session is gone or stale: drop its cookie so the nonce request's fresh
        # __Host-mpc_session (which carries the nonce) is the only one sent to /api/auth/verify
        self._drop_cookie('__Host-mpc_session')
        st, d = self.json('POST', '/api/auth/nonce')
        if st != 200 or not d.get('nonce'):
            raise RuntimeError(f'nonce: {st} {d}')
        msg = siwe_message(self.acc.address, d['nonce'])
        st, d = self.json('POST', '/api/auth/verify', {'message': msg, 'signature': self.acc.sign_message(msg)})
        if st != 200:
            raise RuntimeError(f'verify: {st} {d}')
        return True
