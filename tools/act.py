"""Dev tool: open an account, sign in, run a list of UI steps, log /my-mine and /api traffic.
python tools/act.py <account#> <view> "click:Dig ×3" "wait:5" "click:Send the cart" ... [--headed]"""
import asyncio
import json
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
    return v['status']


async def main():
    n = int(sys.argv[1])
    view = sys.argv[2]
    steps = [a for a in sys.argv[3:] if not a.startswith('--')]
    acc = [a for a in accounts.load() if a.n == n][0]
    if not http.ensure_proxy(acc):
        return
    traffic = []

    async def on_resp(r):
        u = r.url
        if 'globalmpc' in u and ('/my-mine' in u or '/api/' in u) and 'telemetry' not in u:
            try:
                body = await r.text()
            except Exception:
                body = ''
            req = r.request
            traffic.append({'t': time.strftime('%H:%M:%S'), 'm': req.method, 'u': u.split('globalmpc.tech')[1],
                            'st': r.status, 'req': (req.post_data or '')[:3000], 'resp': body[:6000]})
            log('net', f'{req.method} {u.split("globalmpc.tech")[1][:70]} {r.status} {body[:160]!r}')

    async with Browser(acc, headless='--headed' not in sys.argv) as b:
        b.page.on('response', lambda r: asyncio.ensure_future(on_resp(r)))
        await b.page.goto(SITE + '/?view=' + view, wait_until='domcontentloaded', timeout=60000)
        await asyncio.sleep(2)
        log(acc.tag, f'signin {await signin(b)}')
        await b.page.goto(SITE + '/?view=' + view, wait_until='domcontentloaded', timeout=60000)
        await asyncio.sleep(8)
        for btn in ('Reject',):
            try:
                await b.page.get_by_role('button', name=btn, exact=True).click(timeout=2000)
            except Exception:
                pass
        for st in steps:
            kind, _, arg = st.partition(':')
            log('step', st)
            try:
                if kind == 'click':
                    await b.page.get_by_role('button', name=arg, exact=True).locator('visible=true').first.click(timeout=10000)
                elif kind == 'text':
                    await b.page.get_by_text(arg, exact=False).first.click(timeout=10000)
                elif kind == 'claimall':
                    for _ in range(8):
                        loc = b.page.locator('button:enabled', has_text='Claim').locator('visible=true')
                        if await loc.count() == 0:
                            break
                        el = loc.first
                        card = await el.evaluate("e => (e.closest('article,li,section,div[class*=card]')||e.parentElement).innerText.slice(0,80)")
                        log('claim', card.replace(chr(10), ' | '))
                        await el.scroll_into_view_if_needed()
                        await el.click(timeout=5000)
                        await asyncio.sleep(float(arg or 30))
                elif kind == 'wait':
                    await asyncio.sleep(float(arg))
                elif kind == 'goto':
                    await b.page.goto(SITE + '/?view=' + arg, wait_until='domcontentloaded')
                    await asyncio.sleep(6)
                elif kind == 'shot':
                    await b.page.screenshot(path=os.path.join(OUT, f'{n}_{arg}.png'))
                elif kind == 'dump':
                    with open(os.path.join(OUT, f'{n}_{arg}.txt'), 'w', encoding='utf-8') as f:
                        f.write(await b.page.inner_text('body'))
            except Exception as e:
                log('step', f'FAIL {st}: {str(e)[:200]}')
        await asyncio.sleep(3)
        log(acc.tag, f'signed: {b.signed}')
    with open(os.path.join(OUT, f'{n}_traffic_{time.strftime("%H%M%S")}.json'), 'w', encoding='utf-8') as f:
        json.dump(traffic, f, ensure_ascii=False, indent=1)


asyncio.run(main())
