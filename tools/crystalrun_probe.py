"""Start one Crystal Run (rules 5 / protocol 3) and dump the `current` shape: lease, rowSeeds, snapshot,
moves — so the protocol-3 player can be written against the real fields. Leaves the run unfinished (the
server keeps verified progress; it can be resumed or will expire at reset).

python tools/crystalrun_probe.py [account#]
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import accounts, http  # noqa: E402
from lib.http import Client  # noqa: E402
from lib.log import log  # noqa: E402


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    acc = [a for a in accounts.load() if a.n == n][0]
    if not http.ensure_proxy(acc):
        log('probe', 'нет прокси'); return
    c = Client(acc)
    c.login()
    st, g = c.json('GET', '/api/crystal-run')
    log('probe', f'state {st}: rules={g.get("rules")} protocol={g.get("protocol")} '
                 f'runs={[(r.get("slot"), r.get("credit")) for r in g.get("runs") or []]} current={bool(g.get("current"))}')
    if not g.get('current'):
        runs = g.get('runs') or []
        if len(runs) >= 3:
            log('probe', 'все 3 забега сыграны'); return
        body = {'slot': len(runs) + 1, 'moves': '', 'wallet': g['wallet'], 'day': g['day'],
                'rules': 5, 'protocol': 3}
        st, g = c.json('POST', '/api/crystal-run', body)
        log('probe', f'start {st}')
    cur = g.get('current') or {}
    log('probe', f'current keys: {list(cur)}')
    log('probe', f'  slot={cur.get("slot")} seed={cur.get("seed")} tick/snapshot={cur.get("snapshot")}')
    log('probe', f'  lease={cur.get("lease")}')
    rs = cur.get('rowSeeds') or {}
    log('probe', f'  rowSeeds: {len(rs)} шт, from={cur.get("rowSeedsFrom")}, keys={sorted(rs, key=lambda x: int(x))[:12]}')
    log('probe', f'  moves present: {"moves" in cur} (len={len(cur.get("moves") or "")})')
    log('probe', f'  full current = {json.dumps(cur)[:1200]}')


if __name__ == '__main__':
    main()
