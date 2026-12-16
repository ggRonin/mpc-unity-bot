import asyncio, os, sys, json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import accounts, http
from lib.game import Game
async def main():
    acc=[a for a in accounts.load() if a.n==int(sys.argv[1])][0]
    g=Game(acc)
    from lib.browser import Browser
    async with Browser(acc) as b:
        g.b,g.p=b,b.page
        for view in sys.argv[2:]:
            await g.goto(view, settle=9)
            await g.signin()
            info = await g.p.evaluate("""() => [...document.querySelectorAll('button')].filter(e=>e.offsetParent!==null).map(e=>({t:e.innerText.trim().replace(/\\s+/g,' ').slice(0,50), aria:e.getAttribute('aria-label'), dis:e.disabled||e.getAttribute('aria-disabled')}))""")
            print('==', view); [print('  ', x) for x in info]
            await g.p.screenshot(path=f'state/probe/btn_{view}.png')
asyncio.run(main())
