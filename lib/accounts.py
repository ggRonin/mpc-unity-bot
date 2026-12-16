"""accounts.txt: one account per line, `seed phrase or private key,user:pass@host:port` (an old 3rd column,
an email, is still read and kept).
Proxy.txt: spare proxies.

A proxy that Vercel blocks (Security Checkpoint) is swapped for a working spare from Proxy.txt; the new pair
is written back to accounts.txt (a copy of the old file goes to backups/ first). A replaced proxy is
remembered in state/bad_proxies.json and not handed out again for a day."""
import json
import os
import random
import shutil
import threading
import time

from eth_account import Account

from .log import ROOT, log

Account.enable_unaudited_hdwallet_features()

ACCOUNTS = os.path.join(ROOT, 'accounts.txt')
SPARES = os.path.join(ROOT, 'Proxy.txt')
STATE = os.path.join(ROOT, 'state')
BAD = os.path.join(STATE, 'bad_proxies.json')
os.makedirs(STATE, exist_ok=True)
_lock = threading.RLock()


def is_private_key(secret):
    """64 hex characters, with or without 0x: a private key. Anything else is taken as a seed phrase."""
    s = secret.strip()
    s = s[2:] if s.lower().startswith('0x') else s
    return len(s) == 64 and all(c in '0123456789abcdefABCDEF' for c in s)


def account_from(secret):
    """An eth_account account from either a private key or a seed phrase (first address, m/44'/60'/0'/0/0)."""
    s = secret.strip()
    if is_private_key(s):
        return Account.from_key(s if s.lower().startswith('0x') else '0x' + s)
    return Account.from_mnemonic(' '.join(s.split()))


class Acc:
    def __init__(self, n, secret, proxy, email=''):
        self.n = n                    # line number in accounts.txt (1-based, counting non-empty lines)
        self.mnemonic = secret        # the secret as written in accounts.txt: a seed phrase or a private key
        self.kind = 'key' if is_private_key(secret) else 'seed'
        self.proxy = proxy
        self.email = email
        self._acct = account_from(secret)
        self.address = self._acct.address
        self.key = self._acct.key

    @property
    def tag(self):
        return f'#{self.n:02d} {self.address[:6]}…{self.address[-4:]}'

    def sign_message(self, text):
        from eth_account.messages import encode_defunct
        sig = self._acct.sign_message(encode_defunct(text=text)).signature.hex()
        return sig if sig.startswith('0x') else '0x' + sig

    def sign_message_bytes(self, data: bytes):
        from eth_account.messages import encode_defunct
        sig = self._acct.sign_message(encode_defunct(primitive=data)).signature.hex()
        return sig if sig.startswith('0x') else '0x' + sig

    def sign_typed(self, typed):
        from eth_account.messages import encode_typed_data
        sig = self._acct.sign_message(encode_typed_data(full_message=typed)).signature.hex()
        return sig if sig.startswith('0x') else '0x' + sig


def _read_lines(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding='utf-8') as f:
        return [l.strip() for l in f if l.strip() and not l.strip().startswith('#')]


def parse(line):
    """`secret,proxy[,email]` -> (secret, proxy, email); secret is a seed phrase or a private key"""
    parts = [x.strip() for x in line.split(',')]
    if len(parts) < 2:
        return None
    return parts[0], parts[1], (parts[2] if len(parts) > 2 else '')


def load():
    out = []
    for i, line in enumerate(_read_lines(ACCOUNTS), 1):
        p = parse(line)
        if not p:
            log('accounts', f'строка {i}: нет прокси, пропуск')
            continue
        try:
            out.append(Acc(i, *p))
        except Exception:   # never print the exception: it carries the mnemonic
            log('accounts', f'строка {i}: не читается ни как сид-фраза, ни как приватный ключ — пропуск')
    return out


def _bad():
    try:
        with open(BAD, encoding='utf-8') as f:
            d = json.load(f)
    except Exception:
        d = {}
    now = time.time()
    return {k: v for k, v in d.items() if now - v < 86400}


def mark_bad(proxy):
    with _lock:
        d = _bad()
        d[proxy] = time.time()
        with open(BAD, 'w', encoding='utf-8') as f:
            json.dump(d, f)


def spare_candidates():
    """Spares not used by any account and not recently bad, shuffled."""
    with _lock:
        used = {parse(l)[1] for l in _read_lines(ACCOUNTS) if parse(l)}
        bad = _bad()
        c = [p for p in _read_lines(SPARES) if p not in used and p not in bad]
    random.shuffle(c)
    return c


def replace_proxy(acc, new_proxy):
    """Writes the account's new proxy into accounts.txt (backup first)."""
    with _lock:
        os.makedirs(os.path.join(ROOT, 'backups'), exist_ok=True)
        shutil.copy2(ACCOUNTS, os.path.join(ROOT, 'backups', time.strftime('accounts_%Y%m%d_%H%M%S.txt')))
        with open(ACCOUNTS, encoding='utf-8') as f:
            raw = f.read().splitlines()
        done = False
        for i, line in enumerate(raw):
            p = parse(line.strip()) if line.strip() else None
            if p and p[0] == acc.mnemonic:
                raw[i] = f'{acc.mnemonic},{new_proxy}' + (f',{p[2]}' if p[2] else '')
                done = True
                break
        if not done:
            raise RuntimeError('account line not found')
        tmp = ACCOUNTS + '.tmp'
        with open(tmp, 'w', encoding='utf-8', newline='\r\n') as f:
            f.write('\n'.join(raw) + '\n')
        os.replace(tmp, ACCOUNTS)
        old = acc.proxy
        acc.proxy = new_proxy
        mark_bad(old)
        log(acc.tag, f'прокси заменён: …{old.split("@")[-1]} → …{new_proxy.split("@")[-1]}')
