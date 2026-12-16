"""One account's daily round on app.globalmpc.tech, played through the site itself (lib/browser.py).

Order: sign in → Daily Word → quests that are ready (link quests are opened first) → digs + send the cart →
refine → claim Credit → quests again (the digs complete daily ones). Every step has its own attempt limit;
a failed step is logged and the round goes on with the next one."""
import asyncio
import re
import time

from . import net, word
from .browser import Browser
from .http import SITE, siwe_message
from .log import log
from .settings import settings

POPUP_BUTTONS = ['Done', 'Got it', 'Close all', 'Reject', 'Keep and continue']


class Game:
    def __init__(self, acc):
        self.acc = acc
        self.cfg = settings()
        self.b = None
        self.p = None
        self.out = {}          # summary of the round
        self.ref = str(self.cfg.get('referral') or '').strip()

    def log(self, msg):
        log(self.acc.tag, msg)

    # ---------- page helpers ----------
    async def fetch(self, path, method='GET', body=None, headers=None):
        await asyncio.to_thread(net.wait_online, self.acc.tag)
        return await self.b.fetch(path, method, body, headers)

    async def goto(self, view, settle=6):
        await asyncio.to_thread(net.wait_online, self.acc.tag)
        url = SITE + '/?view=' + view
        for attempt in range(3):
            try:
                await self.p.goto(url, wait_until='domcontentloaded', timeout=60000)
                break
            except Exception as e:
                if attempt == 2:
                    raise
                self.log(f'страница не открылась ({str(e)[:80]}), повтор')
                await asyncio.sleep(5 + attempt * 5)
        await asyncio.sleep(settle)
        title = await self.p.title()
        if 'Checkpoint' in title:
            raise Blocked('Vercel Security Checkpoint')
        await self.popups()

    async def popups(self):
        """Closes result dialogs and banners that would cover the next button."""
        for _ in range(4):
            closed = False
            for name in POPUP_BUTTONS:
                loc = self.p.get_by_role('button', name=name, exact=True).locator('visible=true')
                try:
                    if await loc.count():
                        await loc.first.click(timeout=3000)
                        closed = True
                        await asyncio.sleep(0.8)
                except Exception:
                    pass
            if not closed:
                return

    async def button(self, name, exact=True, regex=None):
        """The first visible, enabled button with this name, or None."""
        if regex:
            loc = self.p.get_by_role('button', name=re.compile(regex))
        else:
            loc = self.p.get_by_role('button', name=name, exact=exact)
        loc = loc.locator('visible=true')
        n = await loc.count()
        for i in range(n):
            el = loc.nth(i)
            try:
                if await el.is_enabled() and (await el.get_attribute('aria-disabled')) != 'true':
                    return el
            except Exception:
                continue
        return None

    async def click_and_wait(self, el, url_part, timeout=90):
        """Clicks and waits for a response whose URL contains url_part. Returns (status, json) or None."""
        try:
            async with self.p.expect_response(lambda r: url_part in r.url and r.request.method == 'POST',
                                              timeout=timeout * 1000) as info:
                await el.scroll_into_view_if_needed(timeout=5000)
                await el.click(timeout=10000)
            r = await info.value
            try:
                j = await r.json()
            except Exception:
                j = None
            return r.status, j
        except Exception as e:
            self.log(f'нет ответа {url_part}: {str(e)[:100]}')
            return None

    # ---------- sign in ----------
    async def session_ok(self):
        s = await self.fetch('/api/auth/session')
        return s['status'] == 200 and ((s['json'] or {}).get('address') or '').lower() == self.acc.address.lower()

    async def signin(self):
        if await self.session_ok():
            return True
        # as a person does: the site's own sign-in sheet, the wallet signs the SIWE message
        for attempt in range(3):
            for name in ('Join Unity', 'Connect Wallet', 'Sign in'):
                el = await self.button(name)
                if el:
                    try:
                        await el.click(timeout=5000)
                    except Exception:
                        pass
                    await asyncio.sleep(3)
                    wallet = await self.button('Rabby Wallet', exact=False)
                    if wallet:
                        await wallet.click()
                        await asyncio.sleep(3)
                    sign = await self.button('Sign in')
                    if sign:
                        await sign.click()
                        await asyncio.sleep(6)
                    if await self.session_ok():
                        self.log('вход выполнен')
                        await self.goto('dig')
                        return True
            await asyncio.sleep(3)
        # fallback: the same SIWE request made directly from the page
        n = await self.fetch('/api/auth/nonce', 'POST')
        if n['status'] == 200 and (n['json'] or {}).get('nonce'):
            msg = siwe_message(self.acc.address, n['json']['nonce'])
            v = await self.fetch('/api/auth/verify', 'POST', {'message': msg, 'signature': self.acc.sign_message(msg)})
            if v['status'] == 200:
                self.log('вход выполнен (запрос со страницы)')
                await self.goto('dig')
                return await self.session_ok()
        return False

    # ---------- daily word ----------
    async def daily_word(self):
        t = await self.fetch('/api/word/today')
        if t['status'] != 200:
            self.log(f'Daily Word недоступен: {t["status"]}')
            return
        d = t['json']
        day = d['day']
        for g in d['guesses']:
            word.record(day, g['word'], g['marks'])
        if d['status'] != 'playing':
            self.out['word'] = d['status']
            return
        guesses = [(g['word'], g['marks']) for g in d['guesses']]
        invalid_in_row = 0
        while len(guesses) < d.get('maxGuesses', 6):
            w = word.next_guess(day, guesses)
            if not w:
                self.log('Daily Word: в словаре нет подходящих слов')
                break
            r = await self.fetch('/api/word/guess', 'POST', {'day': day, 'attempt': len(guesses), 'word': w})
            j = r['json'] or {}
            if r['status'] != 200:
                if j.get('error') == 'invalid_word':
                    word.record(day, w, invalid=True)
                    invalid_in_row += 1
                    if invalid_in_row > 15:
                        break
                    continue
                self.log(f'Daily Word: {r["status"]} {j}')
                break
            invalid_in_row = 0
            word.record(day, w, j.get('marks'), answer=j.get('answer'))
            guesses.append((w, j.get('marks')))
            if j.get('status') != 'playing':
                self.out['word'] = f'{j.get("status")} за {len(guesses)}'
                self.log(f'Daily Word: {j.get("status")} ({w}) за {len(guesses)} попыток, награда {j.get("reward")}')
                return

    # ---------- quests ----------
    async def quests_state(self):
        q = await self.fetch('/api/quests')
        return (q['json'] or {}) if q['status'] == 200 else {}

    @staticmethod
    def ready(q):
        if q.get('state') != 'available':
            return False
        progs = [p for p in (q.get('activityProgress'), q.get('onchainProgress')) if p]
        return all(p.get('status') == 'met' for p in progs)

    async def open_links(self, qs):
        todo = [q for q in qs if q.get('state') == 'available' and q.get('linkUrl')]
        if not todo:
            return 0
        for q in todo:
            r = await self.fetch('/api/quest/link-open', 'POST', {'questKey': q['key']})
            if r['status'] != 200:
                self.log(f'ссылка {q["key"]}: {r["status"]} {r["json"]}')
            await asyncio.sleep(1.5)
        wait = max(q.get('openGapSeconds') or 0 for q in todo) + 5
        self.log(f'открыл ссылки заданий: {len(todo)}, жду {wait} с')
        await asyncio.sleep(wait)
        return len(todo)

    async def claim_quests(self, with_links):
        st = await self.quests_state()
        if st.get('viewer') not in (None, 'ok'):
            self.log(f'задания: {st.get("viewer")}')
            return
        qs = st.get('quests', [])
        if with_links and self.cfg.get('link_quests', True):
            await self.open_links(qs)
            qs = (await self.quests_state()).get('quests', qs)
        cands = [q for q in qs if self.ready(q)]
        if not cands:
            return
        await self.goto('quest', settle=7)
        got = 0
        for q in cands:
            title = (q.get('content') or {}).get('title') or q['key']
            for attempt in range(3):
                btn, label = await self.quest_button(title)
                if not btn:
                    break
                if label == 'Go':
                    # the card still offers the link: open it as a person would, close the tab, wait the gap
                    try:
                        async with self.p.context.expect_page(timeout=8000) as pinfo:
                            await btn.click(timeout=8000)
                        tab = await pinfo.value
                        await asyncio.sleep(3)
                        await tab.close()
                    except Exception:
                        pass
                    await asyncio.sleep((q.get('openGapSeconds') or 15) + 4)
                    continue
                if label != 'Claim':
                    break
                res = await self.click_and_wait(btn, '/api/relay/submit', timeout=75)
                await asyncio.sleep(2)
                await self.p.keyboard.press('Escape')
                await self.popups()
                if res and res[0] == 200:
                    got += 1
                    self.log(f'задание «{title}»: +{q.get("amount")} {q.get("rewardAsset")} ({(res[1] or {}).get("state")})')
                    break
                self.log(f'задание «{title}»: не получилось ({res}), попытка {attempt + 1}')
                await asyncio.sleep(5)
        self.out['quests'] = self.out.get('quests', 0) + got

    async def quest_button(self, title):
        """The visible action button (Claim / Go / ...) of the quest card with this title."""
        label = await self.p.evaluate("""(title) => {
            document.querySelectorAll('[data-gmpc-btn]').forEach(e => e.removeAttribute('data-gmpc-btn'));
            const vis = (e) => e.offsetParent !== null && getComputedStyle(e).visibility !== 'hidden';
            const heads = [...document.querySelectorAll('h1,h2,h3,h4,p,span,div,strong,b')]
                .filter(e => vis(e) && e.children.length === 0 && e.textContent.trim() === title);
            for (const h of heads) {
                let el = h;
                for (let i = 0; i < 8 && el; i++, el = el.parentElement) {
                    const bs = [...el.querySelectorAll('button')].filter(b => vis(b) && ['Claim', 'Go', 'Locked', 'Done', 'Claimed'].includes(b.innerText.trim()));
                    if (bs.length === 1) { bs[0].setAttribute('data-gmpc-btn', '1'); return bs[0].disabled || bs[0].getAttribute('aria-disabled') === 'true' ? 'disabled' : bs[0].innerText.trim(); }
                    if (bs.length > 1) break;
                }
            }
            return null;
        }""", title)
        if not label or label == 'disabled':
            return None, label
        return self.p.locator('[data-gmpc-btn="1"]'), label

    # ---------- mine ----------
    async def snapshot(self):
        s = await self.fetch('/my-mine/snapshot')
        return s['json'] if s['status'] == 200 else None

    async def dig(self):
        await self.goto('dig', settle=8)
        dug = 0
        for _ in range(12):
            el = await self.button(None, regex=r'^Dig ×\d+$') or await self.button('Dig 1') or await self.button('Dig')
            if not el:
                break
            label = (await el.inner_text()).strip()
            res = await self.click_and_wait(el, '/my-mine/draw', timeout=40)
            await asyncio.sleep(3)
            await self.popups()
            if not res or res[0] != 200:
                self.log(f'копка не прошла: {res}')
                break
            m = re.search(r'(\d+)', label)
            dug += int(m.group(1)) if m else 1
            await asyncio.sleep(2)
        if dug:
            self.log(f'накопал: {dug}')
        self.out['dug'] = dug
        await self.send_cart()

    async def send_cart(self):
        sent = 0
        for _ in range(4):
            el = await self.button('Send the cart')
            if not el:
                break
            res = await self.click_and_wait(el, '/my-mine/record/submit', timeout=90)
            await asyncio.sleep(4)
            await self.popups()
            if not res or res[0] != 200:
                self.log(f'тележка не ушла: {res}')
                await asyncio.sleep(10)
                continue
            sent += 1
            self.log(f'тележка отправлена ({(res[1] or {}).get("state", "ok")})')
            await asyncio.sleep(3)
        self.out['carts'] = sent

    async def refine(self):
        await self.goto('refine', settle=8)
        done = 0
        for _ in range(3):
            el = await self.button('Start the shift')
            if not el:
                break
            res = await self.click_and_wait(el, '/my-mine/record/submit', timeout=90)
            await asyncio.sleep(4)
            await self.popups()
            if not res or res[0] != 200:
                self.log(f'refine не прошёл: {res}')
                break
            done += 1
            self.log('refine: смена запущена')
        self.out['refine'] = done

    async def claim_credit(self):
        await self.goto('register', settle=8)
        el = await self.button('Claim today') or await self.button('Claim credit')
        if not el:
            return
        await el.click()
        await asyncio.sleep(3)
        go = await self.button('Continue to signature')
        if not go:
            self.log('Credit: нет кнопки подписи')
            return
        res = await self.click_and_wait(go, '/submit', timeout=90)
        await asyncio.sleep(3)
        await self.popups()
        self.log(f'Credit: {res}')
        self.out['credit'] = bool(res and res[0] == 200)

    # ---------- the round ----------
    async def run(self):
        cfg = self.cfg
        t0 = time.time()
        async with Browser(self.acc, headless=cfg.get('headless', True)) as b:
            self.b, self.p = b, b.page
            first = f'?ref={self.ref}&view=dig' if self.ref else '?view=dig'
            await asyncio.to_thread(net.wait_online, self.acc.tag)
            await self.p.goto(SITE + '/' + first, wait_until='domcontentloaded', timeout=60000)
            await asyncio.sleep(6)
            if 'Checkpoint' in await self.p.title():
                raise Blocked('Vercel Security Checkpoint')
            await self.popups()
            if not await self.signin():
                raise RuntimeError('не удалось войти')
            reg = (await self.fetch('/api/register/status'))['json'] or {}
            home = (await self.fetch('/api/home'))['json'] or {}
            if not reg.get('registered'):
                self.log('не зарегистрирован — нужен Telegram + email (register.py), пропуск')
                self.out['skip'] = 'not registered'
                return self.out
            snap = await self.snapshot() or {}
            self.log(f'Crew {snap.get("available")}, Credit {snap.get("credit")}, Energy {(home.get("energy") or {}).get("balance")}, '
                     f'шахта {"есть" if home.get("mineHeld") else "нет"}')
            steps = []
            if cfg.get('word', True):
                steps.append(('word', self.daily_word))
            if cfg.get('quests', True):
                steps.append(('quests', lambda: self.claim_quests(with_links=True)))
            if home.get('mineHeld'):
                if cfg.get('dig', True):
                    steps.append(('dig', self.dig))
                if cfg.get('refine', True):
                    steps.append(('refine', self.refine))
                if cfg.get('claim_credit', True):
                    steps.append(('credit', self.claim_credit))
                if cfg.get('quests', True):
                    steps.append(('quests2', lambda: self.claim_quests(with_links=False)))
            else:
                self.log('доступа к шахте нет (mineHeld=false) — только слово и задания')
            for name, fn in steps:
                for attempt in range(2):
                    try:
                        await fn()
                        break
                    except Blocked:
                        raise
                    except Exception as e:
                        self.log(f'шаг {name}: {str(e)[:160]} (попытка {attempt + 1})')
                        await asyncio.sleep(8)
                        try:
                            await self.goto('dig')
                        except Exception:
                            pass
            snap = await self.snapshot() or {}
            self.out['crew_left'] = snap.get('available')
            self.log(f'готово за {int(time.time() - t0)} с: {self.out}')
        return self.out


class Blocked(Exception):
    pass
