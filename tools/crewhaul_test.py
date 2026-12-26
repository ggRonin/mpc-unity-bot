"""Validate the Crew Haul engine against the server: start one real round, plan a move string, finish,
then compare the server's draws/credit to what the ported engine predicts.

python tools/crewhaul_test.py [account#]
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import accounts, crewhaul as ch, http  # noqa: E402
from lib.http import Client  # noqa: E402
from lib.log import log  # noqa: E402


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 2
    acc = [a for a in accounts.load() if a.n == n][0]
    if not http.ensure_proxy(acc):
        log('test', 'нет прокси'); return
    c = Client(acc)
    c.login()
    st, g = c.json('GET', '/api/crew-haul')
    log(acc.tag, f'state {st}: rules={g.get("rules")} day={g.get("day")} paused={g.get("startsPaused")}')
    done = [r for r in (g.get('runs') or []) if r.get('credit') is not None]
    if g.get('current'):
        cur = g['current']
    elif len(done) >= 3:
        log('test', 'сегодня все 3 раунда уже сыграны этим аккаунтом'); return
    else:
        slot = len(done) + 1
        st, g = c.json('POST', '/api/crew-haul',
                       {'action': 'start', 'day': g['day'], 'slot': slot, 'moves': '',
                        'wallet': g['wallet'], 'rules': ch.RULES})
        if st != 200 or not g.get('current'):
            log('test', f'старт не удался {st} {g}'); return
        cur = g['current']
    slot, seed = cur['slot'], cur['seed']
    log('test', f'раунд slot={slot} seed[{len(seed)}]={seed[:16]}… rules={cur.get("rules")}')

    moves, rig = ch.plan(seed, slot)
    pred = list(rig.collected)
    log('test', f'план: {len(pred)} руды {pred} ~{rig.value():.0f} EV, "1"×{moves.count("1")} "2"×{moves.count("2")}')

    time.sleep(51)
    st, r = c.json('POST', '/api/crew-haul',
                   {'action': 'finish', 'day': g['day'], 'slot': slot, 'moves': moves,
                    'wallet': g['wallet'], 'rules': ch.RULES})
    log('test', f'finish {st}')
    run = next((x for x in (r.get('runs') or []) if x.get('slot') == slot), {})
    dr = run.get('draws') or []
    log('test', f'СЕРВЕР: credit={run.get("credit")}  draws={len(dr)} шт = {dr}')
    log('test', f'СОВПАЛО по числу руды: {len(dr) == len(pred)}')
    if st != 200:
        log('test', f'ошибка: {r.get("error") or r}')


if __name__ == '__main__':
    main()
