"""Registration on app.globalmpc.tech (email + code), under the referral code from settings.json.

    python register.py status [N ...]        which accounts are registered
    python register.py tg N                   Telegram status; if not linked: a mini-app link to open in Telegram
    python register.py tgcheck N              re-checks Telegram (group membership) after linking
    python register.py send N EMAIL           sends the registration code to EMAIL
    python register.py verify N CODE EMAIL    finishes the registration with the code from the letter
"""
import json
import os
import sys
import time

from lib import accounts, http
from lib.log import ROOT, log
from lib.settings import settings


def pick(n):
    for a in accounts.load():
        if a.n == n:
            return a
    sys.exit(f'аккаунта №{n} нет в accounts.txt')


def client(acc):
    try:
        if not http.ensure_proxy(acc):
            sys.exit('нет рабочего прокси')
    except http.SiteDown as e:
        sys.exit(f'{e} — попробуй позже')
    c = http.Client(acc)
    c.login()
    return c


def referral():
    r = str(settings()['referral']).strip()
    return int(r) if r.isdigit() else r


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    cmd = sys.argv[1]
    if cmd == 'status':
        ns = [int(x) for x in sys.argv[2:]] or [a.n for a in accounts.load()]
        for n in ns:
            acc = pick(n)
            try:
                c = client(acc)
                st, d = c.json('GET', '/api/register/status')
                st2, h = c.json('GET', '/api/home')
                log(acc.tag, f'registered={d.get("registered")} chain={d.get("membershipChain")} '
                             f'member={h.get("member")} mine={h.get("mineHeld")} email={acc.email or "-"}')
            except Exception as e:
                log(acc.tag, f'ошибка: {e}')
        return
    n = int(sys.argv[2])
    acc = pick(n)
    if cmd == 'tg':
        c = client(acc)
        st, d = c.json('GET', '/api/telegram/status')
        log(acc.tag, f'telegram: state={d.get("state")} linked={d.get("identityLinked")} '
                     f'user={d.get("username") or "-"} group={d.get("groupUrl")}')
        if d.get('state') != 'member':
            r = {}
            for _ in range(6):
                st, r = c.json('POST', '/api/telegram/mini-app/start', {'replace': bool(d.get('identityLinked')),
                                                                        'runId': os.urandom(8).hex()})
                if st == 200 and r.get('url'):
                    break
                time.sleep(3)
            if r.get('url'):
                url = r['url']
                tail = url.split('startapp=')[1]
                url += ('_' if len(tail) == 43 else '') + os.urandom(10).hex()   # the site adds a click id too
                log(acc.tag, f'1) вступи в группу {d.get("groupUrl")} с нужного Telegram-аккаунта')
                log(acc.tag, f'2) открой в этом же Telegram (ссылка живёт {r.get("ttlSeconds")} с): {url}')
                log(acc.tag, f'3) потом: python register.py tgcheck {n}')
            else:
                log(acc.tag, f'ссылку не дали: {r}')
        return
    if cmd == 'tgcheck':
        c = client(acc)
        st, d = c.json('POST', '/api/telegram/verify', {})
        st2, s = c.json('GET', '/api/telegram/status')
        log(acc.tag, f'verify {st} {d} → state={s.get("state")} user={s.get("username") or "-"}')
        return
    if cmd == 'send':
        email = sys.argv[3] if len(sys.argv) > 3 else acc.email
        if not email:
            sys.exit('укажи email: python register.py send N EMAIL')
        c = client(acc)
        st, d = c.json('GET', '/api/register/status')
        if d.get('registered'):
            log(acc.tag, 'уже зарегистрирован')
            return
        st, d = c.json('POST', '/api/register/send-code', {'email': email, 'referral': referral()})
        if st == 200:
            log(acc.tag, f'код отправлен на {email} (реф {referral()})')
        elif d.get('error') == 'already_registered':
            log(acc.tag, 'сервер: already_registered')
        else:
            log(acc.tag, f'не отправлено: {st} {d}')
    elif cmd == 'verify':
        code = sys.argv[3].strip()
        email = sys.argv[4] if len(sys.argv) > 4 else acc.email
        if not email:
            sys.exit('укажи email: python register.py verify N КОД EMAIL')
        c = client(acc)
        st, d = c.json('POST', '/api/register/verify-code', {'email': email, 'code': code, 'referral': referral(),
                                                             'source': None, 'campaign': None})
        if st == 200 or d.get('error') == 'already_registered':
            st2, s = c.json('GET', '/api/register/status')
            log(acc.tag, f'регистрация: {d if st != 200 else "ok"} → registered={s.get("registered")}')
        else:
            log(acc.tag, f'код не принят: {st} {d}')
    else:
        sys.exit(__doc__)


if __name__ == '__main__':
    from lib import update
    update.restart_if_updated(settings().get('auto_update', True))
    main()
