"""Play one real Crystal Run (rules 5 / protocol 3) end to end and report the server's score/credit,
to validate the protocol-3 player before it goes into the bot.

python tools/crystalrun_test.py [account#]
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import accounts, crystalrun as cr, http  # noqa: E402
from lib.http import Client  # noqa: E402
from lib.log import log  # noqa: E402


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    acc = [a for a in accounts.load() if a.n == n][0]
    if not http.ensure_proxy(acc):
        log('test', 'нет прокси'); return
    c = Client(acc)
    c.login()
    st, g = c.json('GET', '/api/crystal-run')
    log('test', f'state {st}: rules={g.get("rules")} protocol={g.get("protocol")} '
                f'runs={[(r.get("slot"), r.get("credit")) for r in g.get("runs") or []]} current={bool(g.get("current"))}')
    runs = g.get('runs') or []
    if not g.get('current'):
        if len(runs) >= 3:
            log('test', 'все 3 забега сыграны сегодня'); return
        body = {'slot': len(runs) + 1, 'moves': '', 'wallet': g['wallet'], 'day': g['day'],
                'rules': cr.RULES, 'protocol': cr.PROTOCOL}
        st, g = c.json('POST', '/api/crystal-run', body)
        if st != 200 or not g.get('current'):
            log('test', f'старт не удался {st} {g}'); return
    slot = g['current']['slot']
    log('test', f'забег slot={slot} начат — играю до ~19070–20000 очков')
    t0 = time.time()
    try:
        g = cr.play(c, g, (19070, 20000))
    except cr.RunError as e:
        log('test', f'RunError: {e}')
        st, g = c.json('GET', '/api/crystal-run')
    done = next((r for r in (g.get('runs') or []) if r.get('slot') == slot), {})
    log('test', f'ИТОГ за {time.time()-t0:.0f} c: score={done.get("score")} credit={done.get("credit")} '
                f'cleared={done.get("cleared")} interrupted={done.get("interrupted")} caught={done.get("caught")}')
    log('test', f'run fields: {done}')


if __name__ == '__main__':
    main()
