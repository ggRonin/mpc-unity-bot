"""Dev: run chosen Game steps for one account. python tools/step.py N quests word dig refine credit"""
import asyncio, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import accounts, http
from lib.browser import Browser
from lib.game import Game
from lib.http import SITE
async def main():
    acc=[a for a in accounts.load() if a.n==int(sys.argv[1])][0]
    http.ensure_proxy(acc)
    g=Game(acc)
    async with Browser(acc, headless='--headed' not in sys.argv) as b:
        g.b,g.p=b,b.page
        await g.p.goto(SITE+'/?view=dig', wait_until='domcontentloaded'); await asyncio.sleep(6)
        await g.popups(); print('signin', await g.signin())
        m={'quests':lambda: g.claim_quests(True),'quests2':lambda: g.claim_quests(False),'word':g.daily_word,'dig':g.dig,'cart':g.send_cart,'refine':g.refine,'credit':g.claim_credit}
        for st in [a for a in sys.argv[2:] if not a.startswith('--')]:
            await m[st]()
        print(g.out)
asyncio.run(main())
