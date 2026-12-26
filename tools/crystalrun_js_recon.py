"""HTTP recon for the updated Crystal Run engine (rules 5 / protocol 3): sign in, read the live
/api/crystal-run protocol, then download the site's JS chunks and keep the ones that carry the
crystal-run physics so it can be re-ported to Python.

python tools/crystalrun_js_recon.py [account#]
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import accounts, http  # noqa: E402
from lib.http import Client  # noqa: E402
from lib.log import ROOT, log  # noqa: E402

OUT = os.path.join(ROOT, 'state', 'recon', 'js')
os.makedirs(OUT, exist_ok=True)
NEEDLES = ('crystal-run', 'crystalRun', 'Crystal Run', 'rowSeeds', 'checkpoint', 'stalactite',
           'timber', 'magma', 'MAGNET', 'DRILL', 'lane', 'rowSeed', 'protocol')


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    acc = [a for a in accounts.load() if a.n == n][0]
    if not http.ensure_proxy(acc):
        log('recon', 'нет рабочего прокси'); return
    c = Client(acc)
    log(acc.tag, f'login {c.login()}')

    st, g = c.json('GET', '/api/crystal-run')
    with open(os.path.join(OUT, '..', 'crystalrun_state.json'), 'w', encoding='utf-8') as f:
        json.dump({'status': st, 'body': g}, f, ensure_ascii=False, indent=1)
    log('recon', f'/api/crystal-run -> {st}; keys={list(g)[:20]}')
    log('recon', f'rules={g.get("rules")} protocol={g.get("protocol")} current={bool(g.get("current"))}')

    r = c.req('GET', '/?view=crystal-run')
    srcs = re.findall(r'/_next/static/[^"\']+\.js', r.text)
    srcs = sorted(set(srcs))
    log('recon', f'script chunks found: {len(srcs)}')
    hits = []
    for path in srcs:
        try:
            rr = c.req('GET', path)
        except Exception as e:
            log('recon', f'{path}: {e}'); continue
        txt = rr.text
        found = [nd for nd in NEEDLES if nd in txt]
        # keep a chunk only if it looks like the game engine, not just any lane/protocol mention
        strong = any(k in txt for k in ('crystal-run', 'rowSeeds', 'rowSeed', 'stalactite', 'timber'))
        if strong and len(found) >= 2:
            name = path.strip('/').replace('/', '_')[-110:]
            with open(os.path.join(OUT, name), 'w', encoding='utf-8') as f:
                f.write(txt)
            hits.append((name, found, len(txt)))
    log('recon', f'chunks with Crystal Run logic: {len(hits)}')
    for name, found, ln in hits:
        log('recon', f'  {name}  ({ln} b)  {found}')


if __name__ == '__main__':
    main()
