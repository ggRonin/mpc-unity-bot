import asyncio, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import accounts, http
from lib.browser import Browser
from lib.http import SITE
OUT='state/probe'
async def main():
    acc=[a for a in accounts.load() if a.n==int(sys.argv[1])][0]
    http.ensure_proxy(acc)
    async with Browser(acc) as b:
        p=b.page
        p.on('console', lambda m: ('[wallet]' in m.text or m.type=='error') and 'Failed to load' not in m.text and print('CONSOLE', m.text[:300]))
        await p.goto(SITE+'/?view=dig', wait_until='domcontentloaded'); await asyncio.sleep(8)
        try: await p.get_by_role('button', name='Reject', exact=True).click(timeout=2000)
        except Exception: pass
        btns = await p.evaluate("() => [...document.querySelectorAll('button,a')].map(e=>e.innerText.trim()).filter(Boolean).slice(0,60)")
        print('BUTTONS', btns)
        await p.screenshot(path=f'{OUT}/ui_0.png')
        for name in [a for a in sys.argv[2:] if not a.startswith('--')]:
            print('click', name)
            try: await p.get_by_role('button', name=name).locator('visible=true').first.click(timeout=8000)
            except Exception as e: print('fail', str(e)[:150])
            await asyncio.sleep(5)
            btns = await p.evaluate("() => [...document.querySelectorAll('button,a,[role=button]')].map(e=>e.innerText.trim()).filter(Boolean).slice(0,80)")
            print('BUTTONS', btns)
        await p.screenshot(path=f'{OUT}/ui_1.png')
        print('signed', b.signed)
        print('WLOG', await p.evaluate('() => window.__gmpcLog'))
        print('PROV', await p.evaluate('() => [typeof window.ethereum, window.ethereum && window.ethereum.isRabby]'))
        print(await b.fetch('/api/auth/session'))
        if '--cart' in sys.argv:
            b.page.on('response', lambda r: ('/my-mine/record' in r.url or 'relay' in r.url or 'activities/' in r.url) and print('NET', r.request.method, r.url.split('.tech')[1], r.status))
            await p.goto(SITE+'/?view=dig', wait_until='domcontentloaded'); await asyncio.sleep(10)
            await p.get_by_role('button', name='Send the cart').locator('visible=true').first.click(timeout=10000)
            await asyncio.sleep(45)
            await p.screenshot(path=f'{OUT}/ui_cart.png')
            print('signed', b.signed)
asyncio.run(main())
