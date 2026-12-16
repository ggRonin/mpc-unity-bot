"""Dev tool: open one account's browser, sign in, dump the page (text + screenshot) of a view.
python tools/probe.py <account#> [view] [--headed] [--keep SECONDS]"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import accounts, http  # noqa: E402
from lib.browser import Browser  # noqa: E402
from lib.http import SITE, siwe_message  # noqa: E402
from lib.log import ROOT, log  # noqa: E402

OUT = os.path.join(ROOT, 'state', 'probe')
os.makedirs(OUT, exist_ok=True)


async def signin(b):
    s = await b.fetch('/api/auth/session')
    if s['status'] == 200 and ((s['json'] or {}).get('address') or '').lower() == b.acc.address.lower():
        return 'already'
    n = await b.fetch('/api/auth/nonce', 'POST')
    msg = siwe_message(b.acc.address, n['json']['nonce'])
    v = await b.fetch('/api/auth/verify', 'POST', {'message': msg, 'signature': b.acc.sign_message(msg)})
    return v


async def main():
    n = int(sys.argv[1])
    view = sys.argv[2] if len(sys.argv) > 2 and not sys.argv[2].startswith('--') else 'dig'
    headed = '--headed' in sys.argv
    keep = int(sys.argv[sys.argv.index('--keep') + 1]) if '--keep' in sys.argv else 0
    acc = [a for a in accounts.load() if a.n == n][0]
    if not http.ensure_proxy(acc):
        return
    async with Browser(acc, headless=not headed) as b:
        b.page.on('console', lambda m: m.type in ('error',) and log('console', m.text[:200]))
        await b.page.goto(SITE + '/?view=' + view, wait_until='domcontentloaded', timeout=60000)
        await asyncio.sleep(3)
        log(acc.tag, f'title {await b.page.title()}')
        log(acc.tag, f'signin {await signin(b)}')
        await b.page.goto(SITE + '/?view=' + view, wait_until='domcontentloaded', timeout=60000)
        await asyncio.sleep(8)
        txt = await b.page.inner_text('body')
        stamp = time.strftime('%H%M%S')
        with open(os.path.join(OUT, f'{n}_{view}_{stamp}.txt'), 'w', encoding='utf-8') as f:
            f.write(txt)
        await b.page.screenshot(path=os.path.join(OUT, f'{n}_{view}_{stamp}.png'), full_page=True)
        html = await b.page.content()
        with open(os.path.join(OUT, f'{n}_{view}_{stamp}.html'), 'w', encoding='utf-8') as f:
            f.write(html)
        log(acc.tag, f'saved {n}_{view}_{stamp}; signed: {b.signed}')
        if keep:
            await asyncio.sleep(keep)


asyncio.run(main())
