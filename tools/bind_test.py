import asyncio, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import accounts
from lib.browser import Browser
from lib.http import SITE
async def main():
    acc=[a for a in accounts.load() if a.n==1][0]
    async with Browser(acc) as b:
        await b.page.goto(SITE+'/?view=dig', wait_until='domcontentloaded'); await asyncio.sleep(4)
        print(await b.page.evaluate("() => typeof window.__gmpcWallet"))
        try: print(await asyncio.wait_for(b.page.evaluate("() => window.__gmpcWallet(JSON.stringify({id:1,method:'personal_sign',params:['0x6869','0x0']}))"), 15))
        except Exception as e: print('ERR', e)
        print(await b.page.evaluate("() => window.ethereum.request({method:'personal_sign', params:['0x6869', window.ethereum.selectedAddress]}).then(r=>r, e=>'E:'+e.message)"))
asyncio.run(main())
