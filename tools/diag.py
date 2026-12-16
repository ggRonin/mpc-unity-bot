import asyncio, os, sys, json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import accounts, http
from lib.browser import Browser
from lib.http import SITE
async def main():
    acc=[a for a in accounts.load() if a.n==int(sys.argv[1])][0]
    http.ensure_proxy(acc)
    async with Browser(acc) as b:
        b.page.on('console', lambda m: print('console', m.type, m.text[:300]))
        await b.page.goto(SITE+'/?view=dig', wait_until='domcontentloaded'); await asyncio.sleep(10)
        print(await b.page.evaluate('''() => ({ls: Object.fromEntries(Object.keys(localStorage).filter(k=>true).map(k=>[k, localStorage.getItem(k).slice(0,400)])), ck: document.cookie.slice(0,600)})'''))
asyncio.run(main())
