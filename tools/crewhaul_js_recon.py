"""HTTP recon for the Crew Haul engine: sign in with the curl_cffi client (which passes the Vercel
checkpoint), read the live /api/crew-haul protocol, then download the site's JS chunks and keep the
ones that carry the crew-haul / Renaiss game logic so it can be ported to Python.

python tools/crewhaul_js_recon.py [account#]
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import accounts, http  # noqa: E402
from lib.http import SITE, Client  # noqa: E402
from lib.log import ROOT, log  # noqa: E402

OUT = os.path.join(ROOT, 'state', 'recon', 'js')
os.makedirs(OUT, exist_ok=True)
NEEDLES = ('crew-haul', 'crewHaul', 'crewhaul', 'renaiss', 'Renaiss', 'hauled', 'Deep Lode',
           'Powder Room', 'Shallow Seam', 'verifiable', 'draw')


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    acc = [a for a in accounts.load() if a.n == n][0]
    if not http.ensure_proxy(acc):
        log('recon', 'нет рабочего прокси')
        return
    c = Client(acc)
    log(acc.tag, f'login {c.login()}')

    # live protocol
    st, g = c.json('GET', '/api/crew-haul')
    with open(os.path.join(OUT, '..', 'crewhaul_state.json'), 'w', encoding='utf-8') as f:
        import json
        json.dump({'status': st, 'body': g}, f, ensure_ascii=False, indent=1)
    log('recon', f'/api/crew-haul -> {st}; keys={list(g)[:20]}')

    # the app HTML lists its script chunks; pull them all, keep the ones with the engine
    r = c.req('GET', '/?view=crew-haul')
    srcs = re.findall(r'src="(/_next/[^"]+\.js)"', r.text)
    srcs += ['/' + s for s in re.findall(r'"(_next/static/[^"]+\.js)"', r.text)]
    # the build manifest also names chunks not in the HTML
    man = re.findall(r'/_next/static/[^"\']+\.js', r.text)
    srcs = sorted(set(srcs) | set(man))
    log('recon', f'script chunks found: {len(srcs)}')
    hits = []
    for path in srcs:
        try:
            rr = c.req('GET', path)
        except Exception as e:
            log('recon', f'{path}: {e}')
            continue
        txt = rr.text
        name = path.strip('/').replace('/', '_')[-110:]
        found = [nd for nd in NEEDLES if nd in txt]
        if found:
            with open(os.path.join(OUT, name), 'w', encoding='utf-8') as f:
                f.write(txt)
            hits.append((name, found, len(txt)))
    log('recon', f'chunks with game logic: {len(hits)}')
    for name, found, ln in hits:
        log('recon', f'  {name}  ({ln} b)  {found}')


if __name__ == '__main__':
    main()
