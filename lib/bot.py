"""One account's daily round over plain HTTP (no browser).

sign in (SIWE) → participation sync → Daily Word → both check-ins → quests (links opened, then rewards via
relay) → Deep Core (3 runs) → Crystal Run (3 runs) → Crew Haul (3 rounds) → Credit claims (Deep Core, Crystal Run, Word, achievements) → mine: day turn, seam, digs, carts →
claim Credit → pickaxe levels → Market (breadth first) → refine → register → Credit claims again (Collection) →
open votes → quests again. Each step is limited in attempts; a failed step is
logged and the round goes on."""
import random
import time

from . import checkin, crewhaul, crystalrun, deepcore, rewards, word
from .http import Blocked, Client
from .log import log
from .mine import Mine, MineError

from .settings import settings

MAX_REFINE_PASSES = 6
FINAL_OK = ('included', 'succeeded', 'confirmed', 'landed')
# daily quests the mine step works towards: unmet ones mean the mine step has to run again
MINE_QUESTS = ('daily-dig-5', 'daily-dig-10', 'daily-refine-1', 'daily-use-50-crew', 'mine-ore-journey')
CREW_CHECKIN = '0xbae9db4c257809cd23d660b6c0fe438130cdec8e'   # Daily check-in from Quests (gasless relay, opBNB)


class Bot:
    def __init__(self, acc):
        self.acc = acc
        self.cfg = settings()
        self.c = Client(acc)
        self.out = {}
        self.stuck = set()       # Credit claims the server holds: not worth another pass today
        self.reward_target = 0    # what the mine's reward total must reach after this round's Credit claims
        self.failed = set()      # steps the server refused (503, relayer_busy...): worth another pass later

    def log(self, msg):
        log(self.acc.tag, msg)

    # ---------- daily word ----------
    def daily_word(self):
        st, d = self.c.json('GET', '/api/word/today')
        if st != 200:
            self.log(f'Daily Word недоступен: {st}')
            return
        day = d['day']
        for g in d.get('guesses', []):
            word.record(day, g['word'], g['marks'], who=self.acc.address)
        if d.get('status') != 'playing':
            self.out['word'] = d.get('status')
            return
        guesses = [(g['word'], g['marks']) for g in d.get('guesses', [])]
        bad = 0
        while len(guesses) < d.get('maxGuesses', 6):
            w = word.next_guess(day, guesses, self.acc.address)
            if not w:
                self.log('Daily Word: подходящих слов нет')
                return
            st, r = self.c.json('POST', '/api/word/guess', {'day': day, 'attempt': len(guesses), 'word': w})
            if st != 200:
                if r.get('error') == 'invalid_word':
                    word.record(day, w, invalid=True)
                    bad += 1
                    if bad > 15:
                        return
                    continue
                self.log(f'Daily Word: {st} {r}')
                return
            word.record(day, w, r.get('marks'), answer=r.get('answer'), who=self.acc.address)
            guesses.append((w, r.get('marks')))
            if r.get('status') != 'playing':
                self.out['word'] = f'{r.get("status")}/{len(guesses)}'
                self.log(f'Daily Word: {r.get("status")} за {len(guesses)} ({(r.get("answer") or w).upper()})')
                return

    # ---------- quests ----------
    def quests(self):
        st, d = self.c.json('GET', '/api/quests')
        if st != 200:
            return None
        return d

    @staticmethod
    def ready(q):
        if q.get('state') != 'available':
            return False
        progs = [p for p in (q.get('activityProgress'), q.get('onchainProgress')) if p]
        return all(p.get('status') == 'met' for p in progs)

    def open_links(self, qs):
        todo = [q for q in qs if q.get('state') == 'available' and q.get('linkUrl')]
        for q in todo:
            st, r = self.c.json('POST', '/api/quest/link-open', {'questKey': q['key']})
            if st != 200:
                self.log(f'ссылка {q["key"]}: {st} {r}')
            time.sleep(1.2)
        if todo:
            wait = max(q.get('openGapSeconds') or 0 for q in todo) + 4
            self.log(f'открыл ссылки заданий: {len(todo)}, жду {wait} с')
            time.sleep(wait)
        return len(todo)

    def relay_claim(self, kind, quest_key=None):
        body = {'kind': kind}
        if quest_key:
            body['questKey'] = quest_key
        st, ch = self.c.json('POST', '/api/relay/challenge', body)
        if st != 200:
            return False, ch.get('error') or st
        if ch.get('state') == 'in_flight':
            return False, 'in_flight'
        td = ch.get('typedData')
        if not td or not ch.get('challenge'):
            return False, 'bad_response'
        sig = self.acc.sign_typed(td)
        sub = {'challenge': ch['challenge'], 'userSig': sig}
        if ch.get('attemptId') is not None:
            sub['attemptId'] = ch['attemptId']
        if ch.get('activityId'):
            sub['activityId'] = ch['activityId']
        # like the site: a busy relayer gets the SAME signed submit again with a growing pause while the
        # signature is valid (a new challenge each time only queued more attempts), then the challenge's
        # relay status is followed until the tx lands or fails ('sent' is not a result)
        deadline = int((td.get('message') or {}).get('deadline') or ch.get('deadline') or time.time() + 120)
        st, r, delay = 0, {}, 1.5
        while True:
            st, r = self.c.json('POST', '/api/relay/submit', sub)
            err = r.get('error') if isinstance(r, dict) else None
            if st == 200 and r.get('state') in ('landed', 'included', 'confirmed', 'sent', 'signed'):
                break
            busy = st >= 500 or err in ('relayer_busy', 'lane_busy', 'relayer_unfunded', 'send_in_flight') \
                or (isinstance(r, dict) and r.get('pending'))
            if not busy or time.time() + delay > deadline - 10:
                if st != 200:
                    return False, err or st
                break
            time.sleep(delay)
            delay = min(delay * 2, 15)
        state = r.get('state')
        if state in FINAL_OK or state == 'landed':
            return True, state
        state = self.wait_relay(ch['challenge'])
        if state == 'failed':
            aid = r.get('activityId') or ch.get('activityId')
            a = next((x for x in self.activities() if str(x.get('activityId')) == str(aid)), {}) if aid else {}
            self.log(f'релей {kind} {quest_key or ""}: транзакция не прошла {a.get("failureCode") or ""}')
            return False, 'failed'
        return True, state

    def wait_relay(self, challenge, timeout=150):
        """Follows /api/relay/status of a submitted challenge, as the site does. Returns 'landed'/'included',
        'failed', or the last state seen when it takes longer."""
        from urllib.parse import quote
        state = 'sent'
        end = time.time() + timeout
        while time.time() < end:
            time.sleep(3)
            st, d = self.c.json('GET', f'/api/relay/status?challenge={quote(challenge)}')
            if st != 200 or not isinstance(d, dict):
                continue
            state = d.get('state') or state
            if d.get('settled') is False:
                continue
            if state in ('landed', 'included', 'confirmed', 'failed'):
                return state
        return state

    def activities(self):
        st, d = self.c.json('GET', '/api/activities')
        return (d.get('activities') or []) if st == 200 and isinstance(d, dict) else []

    def wait_activity(self, aid, timeout=150):
        """Waits for a relayed activity to land. Returns its final status ('included', 'succeeded', 'failed')
        or the last one seen ('confirming', 'submitting') when it takes longer."""
        state = 'sent'
        end = time.time() + timeout
        while time.time() < end:
            time.sleep(4)
            a = next((x for x in self.activities() if str(x.get('activityId')) == str(aid)), None)
            if a:
                state = a.get('status')
                if state == 'failed':
                    self.log(f'активность {aid} ({a.get("kind")}) не прошла: {a.get("failureCode")}')
                    return state
                if state in FINAL_OK:
                    return state
        return state

    def claim_quests(self, with_links):
        d = self.quests()
        if not d:
            return
        if d.get('viewer') != 'ok':
            self.log(f'задания недоступны: {d.get("viewer")}')
            return
        qs = d.get('quests', [])
        if with_links and self.cfg.get('link_quests', True):
            if self.open_links(qs):
                qs = (self.quests() or {}).get('quests', qs)
        got = 0
        for q in qs:
            if not self.ready(q):
                continue
            title = (q.get('content') or {}).get('title') or q['key']
            for attempt in range(2):
                ok, info = self.relay_claim('quest', q['key'])
                if ok:
                    got += 1
                    self.log(f'задание «{title}»: +{q.get("amount")} {q.get("rewardAsset")} ({info})')
                    break
                if info in ('condition_not_met', 'link_not_opened', 'too_soon', 'locked', 'not_open',
                            'already_completed', 'already_done', 'in_flight', 'daily_cap', 'window'):
                    self.log(f'задание «{title}»: {info}')
                    break
                self.log(f'задание «{title}»: {info} (попытка {attempt + 1})')
                time.sleep(5)
            time.sleep(1.5)
        self.out['quests'] = self.out.get('quests', 0) + got

    # ---------- mine ----------
    def send_cart(self, m):
        r = m.send_cart()
        self.out['cart'] = r.get('state')
        self.out['carts'] = self.out.get('carts', 0) + 1
        self.log(f'тележка отправлена: {r.get("state")} {r.get("txHash") or ""}')

    def mine(self):
        m = Mine(self.c)
        m.ready()
        m.day_turns()
        pre = m.finish_pending_draw()
        s = m.state
        n = m.digs_possible()
        self.log(f'шахта: Crew {s.get("energy")}, накопано сегодня {s.get("mined")}/{s.get("dayCap")}, '
                 f'тележек {(s.get("runs") or {}).get("cart", 0)}/2, можно копнуть {n}')
        dug = pre
        prio = tuple(self.cfg.get('market_priority', [2, 0, 1]))
        if self.cfg.get('dig', True) and n > 0:
            if self.cfg.get('pick_seam', True):
                # the first dig of the day locks the seam: dig the ore the Market buys for refining, so the
                # mined ore joins the bought ore in batches of 5
                try:
                    o = m.pick_seam(prio)
                    if o is not None:
                        self.log(f'шахта: жила {("Si", "Li", "RE")[o]}')
                except MineError as e:
                    self.log(f'выбор жилы: {e}')
            # two carts a day (the same Crew, twice the on-chain records): half the digs, send, the rest, send
            split = self.cfg.get('two_carts', True) and (s.get('runs') or {}).get('cart', 0) == 0 and n >= 2
            plan = [n // 2, n - n // 2] if split else [n]
            for i, want in enumerate(plan):
                while want > 0 and m.digs_possible() > 0:
                    got = m.dig(min(want, 10, m.digs_possible()))
                    if not got:
                        break
                    dug += got
                    want -= got
                    time.sleep(1.5)
                if split and i == 0 and m.state.get('pending'):
                    self.send_cart(m)
                    # the next dig is refused (409 run_changed) until the cart's record is confirmed
                    m.wait_settled(timeout=150)
            self.log(f'накопал {dug}, в тележке {len(m.state.get("pending", []))}')
        self.out['dug'] = dug
        s = m.state
        if s.get('pending') and (s.get('runs') or {}).get('cart', 0) < 2:
            self.send_cart(m)
        try:
            if m.finish_pending():
                self.log('шахта: дописал незавершённый refine')
        except MineError as e:
            self.log(f'незавершённый refine: {e}')
        if self.cfg.get('claim_credit', True):
            try:
                got = m.claim_credit()
                if got is not None:
                    self.log(f'Credit с шахты: +{got}')
                    self.out['mine_credit'] = got
            except MineError as e:
                if 'nothing' not in str(e) and 'already' not in str(e):
                    self.log(f'Credit с шахты: {e}')
                    self.mark_failed('mine', e)
        if (self.cfg.get('pickaxe', True) or self.cfg.get('market', True)) \
                and not m.wait_rewards(self.reward_target):
            self.log('шахта ещё не видит забранные Credit — трачу то, что есть')
        if self.cfg.get('pickaxe', True):
            # the best use of Credit first: a level pays back in days (more A/S/SS/SSS ore on every dig)
            try:
                lv = m.upgrade_pickaxe(int(self.cfg.get('pickaxe_max_level', 3)),
                                       int(self.cfg.get('market_keep_credit', 500)))
                if lv:
                    self.out['pickaxe'] = lv
            except MineError as e:
                self.log(f'кирка: {e}')
        if self.cfg.get('market', True):
            try:
                budget = self.cfg.get('market_daily_budget')
                for o, g, n, cost in m.buy_ore(tuple(self.cfg.get('market_priority', [2, 0, 1])),
                                               int(budget) if budget else None,
                                               int(self.cfg.get('market_keep_credit', 500)),
                                               int(self.cfg.get('market_max_grade', 2))):
                    names = {0: 'Si', 1: 'Li', 2: 'RE'}
                    self.log(f'Market: куплено {n} руды {names.get(o, o)} {"CBA"[g] if g is not None else ""} '
                             f'за {cost} Credit')
                    self.out['bought'] = self.out.get('bought', 0) + n
            except MineError as e:
                self.log(f'Market: {e}')
                self.mark_failed('mine', e)
        if self.cfg.get('refine', True):
            try:
                t = []
                for _ in range(MAX_REFINE_PASSES):   # ore -> Goods, then 5 Goods of a tier -> the next tier
                    r = m.refine()
                    if not r:
                        break
                    t += r
                if t:
                    made = len([p for p in m.state.get('prod') or [] if not p.get('consumed')])
                    self.log(f'refine: {len(t)} парт. → продуктов на складе {made}')
                    self.out['refine'] = len(t)
            except MineError as e:
                self.log(f'refine: {e}')
                self.mark_failed('mine', e)
        if self.cfg.get('register_ore', True):
            try:
                n = m.register_ore(self.cfg.get('register_max_grade', 0), self.cfg.get('register_keep_low', 0),
                                   self.cfg.get('register_rare', True), self.cfg.get('register_every_kind', True))
                if n:
                    self.log(f'зарегистрировал руды: {n} (платит Credit 15 дней)')
                    self.out['registered'] = n
            except MineError as e:
                self.log(f'регистрация руды: {e}')
                self.mark_failed('mine', e)
            self.log_registrations(m)
        self.out['crew'] = m.state.get('energy')

    def log_registrations(self, m):
        """What is paying from tomorrow on, and how many days each kind has left."""
        tomorrow = int(time.time() // 86400) + 1
        regs = m.registrations(tomorrow)
        parts = [f'{name} {regs[o]["count"]} шт., ещё {regs[o]["ends"] - tomorrow + 1} дн.' if o in regs
                 else f'{name} нет' for o, name in enumerate(('Si', 'Li', 'RE'))]
        total = sum(r['a_day'] for r in regs.values())
        self.log(f'регистрации: {"; ".join(parts)}; завтра ~{total:.0f} Credit')

    # ---------- deep core ----------
    def deep_core(self):
        st, g = self.c.json('GET', '/api/deep-core')
        if st != 200:
            self.log(f'Deep Core недоступен: {st} {g.get("error") or ""}')
            return
        played = 0
        while True:
            runs = g.get('runs') or []
            cur = g.get('current')
            if not cur and (len(runs) >= 3 or g.get('startsPaused')):
                break
            if not cur:
                body = {'slot': len(runs) + 1, 'moves': '', 'wallet': g['wallet'], 'day': g['day'], 'rules': 4}
                st, g2 = self.c.json('POST', '/api/deep-core', body)
                if st == 409:
                    st, g2 = self.c.json('GET', '/api/deep-core')
                if st != 200 or not g2.get('current'):
                    self.log(f'Deep Core: старт не удался {st} {g2.get("error") or ""}')
                    break
                g = g2
                cur = g['current']
                t0 = time.time()
            else:
                t0 = time.time() - 5      # a run left unfinished earlier: replay it from the start
            if g.get('rules') != 4:
                self.log(f'Deep Core: правила изменились ({g.get("rules")}) — пропуск')
                break
            lo, hi = self.cfg.get('deep_core_score', [17000, 20000])
            moves, s = deepcore.plan_range(cur['seed'], lo, hi)
            # the run lasts as long as its ticks do (50 ms each), like a real game
            wait = len(moves) * deepcore.TICK_MS / 1000 + random.uniform(1.5, 6) - (time.time() - t0)
            if wait > 0:
                time.sleep(wait)
            body = {'slot': cur['slot'], 'moves': deepcore.encode(moves), 'wallet': g['wallet'], 'day': g['day'],
                    'rules': 4}
            st, g2 = self.c.json('POST', '/api/deep-core', body)
            if st != 200:
                self.log(f'Deep Core: забег {cur["slot"]} не принят {st} {g2.get("error") or ""}')
                break
            g = g2
            done = next((r for r in g.get('runs') or [] if r.get('slot') == cur['slot']), {})
            played += 1
            self.log(f'Deep Core: забег {cur["slot"]}/3 — {done.get("score")} очков, +{done.get("credit")} Credit'
                     f'{" (ядро достигнуто)" if done.get("cleared") else ""}')
            time.sleep(random.uniform(2, 6))
        self.out['core'] = played
        self.dc_state = g

    # ---------- crystal run ----------
    def crystal_run(self):
        """Three rewarded 90 s runs a day, played in real time (lib/crystalrun.py)."""
        played = 0
        for _ in range(6):                    # 3 runs, with room for resuming an interrupted one
            st, g = self.c.json('GET', '/api/crystal-run')
            if st != 200:
                self.log(f'Crystal Run недоступен: {st} {g.get("error") or ""}')
                self.mark_failed('crystal_run', f'{st} {g.get("error")}')
                break
            if g.get('rules') != crystalrun.RULES or g.get('protocol') != crystalrun.PROTOCOL:
                self.log(f'Crystal Run: правила изменились ({g.get("rules")}/{g.get("protocol")}) — пропуск')
                break
            runs = g.get('runs') or []
            if not g.get('current'):
                if len(runs) >= 3:
                    break
                if g.get('startsPaused'):
                    self.log('Crystal Run: старты на паузе')
                    break
                body = {'slot': len(runs) + 1, 'moves': '', 'wallet': g['wallet'], 'day': g['day'],
                        'rules': crystalrun.RULES, 'protocol': crystalrun.PROTOCOL}
                st, g2 = self.c.json('POST', '/api/crystal-run', body)
                if st != 200 or not g2.get('current'):
                    self.log(f'Crystal Run: старт не удался {st} {g2.get("error") or ""}')
                    self.mark_failed('crystal_run', f'{st} {g2.get("error")}')
                    break
                g = g2
            slot = g['current']['slot']
            self.log(f'Crystal Run: забег {slot}/3 начат, займёт около 2–2,5 мин')
            try:
                g = crystalrun.play(self.c, g, self.cfg.get('crystal_run_score', [19070, 20000]))
            except crystalrun.RunError as e:
                self.log(f'Crystal Run: забег {slot} прерван — {e}')
                time.sleep(random.uniform(5, 10))
                continue                      # the server keeps the verified part; ask it what is left
            done = next((r for r in g.get('runs') or [] if r.get('slot') == slot), {})
            played += 1
            how = 'шахта пройдена' if done.get('cleared') else 'прерван' if done.get('interrupted') else 'дракон догнал'
            self.log(f'Crystal Run: забег {slot}/3 — {done.get("score")} очков, +{done.get("credit")} Credit ({how})')
            time.sleep(random.uniform(3, 8))
        self.out['crystal'] = played

    # ---------- crew haul ----------
    def crew_haul(self):
        """Three 50-second Crew Haul rounds a day. action=start gives a seed; the board of ore deposits is
        derived from it by the Renaiss verifiable draw, so the round is fully determined by (seed, slot, moves).
        The planner in lib.crewhaul searches for the 1000-char move string (one [012] digit per 50 ms tick)
        that hauls the most valuable ore — each ore reaching the surface powers a Credit draw (copper 1-40,
        quartz 30-80, gold 80-150, deep gold 150-250). After starting, the round must run its 50 s of wall
        clock before action=finish, which settles it; a finished round also completes the daily Crew Haul
        quest (+20 Crew). The slot picks the layout: 1 Shallow Seam, 2 Powder Room (TNT), 3 Deep Lode."""
        RULES = crewhaul.RULES            # 14: the API protocol version (not the layout)
        TICKS = crewhaul.TICKS            # 1000 ticks = 50 s
        played, earned = 0, 0
        for _ in range(6):                # 3 rounds, with room to resume an interrupted one
            st, g = self.c.json('GET', '/api/crew-haul')
            if st != 200:
                self.log(f'Crew Haul недоступен: {st} {g.get("error") or ""}')
                self.mark_failed('crew_haul', f'{st} {g.get("error")}')
                break
            if g.get('rules') != RULES:
                self.log(f'Crew Haul: правила изменились ({g.get("rules")}) — пропуск')
                break
            done = [r for r in (g.get('runs') or []) if r.get('credit') is not None]
            if len(done) >= 3:
                break
            cur = g.get('current')
            if not cur:
                if g.get('startsPaused'):
                    self.log('Crew Haul: старты на паузе')
                    break
                slot = len(done) + 1
                body = {'action': 'start', 'day': g['day'], 'slot': slot, 'moves': '', 'wallet': g['wallet'],
                        'rules': RULES}
                st, g2 = self.c.json('POST', '/api/crew-haul', body)
                if st != 200 or not g2.get('current'):
                    self.log(f'Crew Haul: старт не удался {st} {g2.get("error") or ""}')
                    self.mark_failed('crew_haul', f'{st} {g2.get("error")}')
                    break
                g = g2
                cur = g['current']
            slot, seed = cur['slot'], cur.get('seed')
            try:
                moves, rig = crewhaul.plan(seed, slot)
            except Exception as e:                       # never lose the round to a planner bug: idle it
                self.log(f'Crew Haul: планировщик не сработал ({type(e).__name__}: {e}) — холостой раунд')
                moves, rig = '0' * TICKS, None
            ore = len(rig.collected) if rig else 0
            self.log(f'Crew Haul: раунд {slot}/3 начат — цель {ore} руды (~{rig.value():.0f} Credit), 50 с'
                     if rig else f'Crew Haul: раунд {slot}/3 начат, 50 с')
            time.sleep(51 + random.uniform(0.5, 3))      # the round must run its 50 s before finish
            body = {'action': 'finish', 'day': g['day'], 'slot': slot, 'moves': moves,
                    'wallet': g['wallet'], 'rules': RULES}
            st, r = self.c.json('POST', '/api/crew-haul', body)
            if st != 200:
                self.log(f'Crew Haul: раунд {slot} не завершён {st} {r.get("error") or ""}')
                self.mark_failed('crew_haul', f'{st} {r.get("error")}')
                time.sleep(random.uniform(4, 8))
                continue                                 # ask the server what is left, resume
            run = next((x for x in r.get('runs') or [] if x.get('slot') == slot), {})
            credit = run.get('credit') or 0
            played += 1
            earned += credit
            self.log(f'Crew Haul: раунд {slot}/3 — +{credit} Credit за {len(run.get("draws") or [])} руды')
            time.sleep(random.uniform(3, 7))
        if played:
            self.log(f'Crew Haul: сыграно {played}, добыто +{earned} Credit')
        self.out['crew_haul'] = played

    def claim_rewards(self):
        """Credit rewards waiting for a claim: Deep Core days, Daily Word days, finished achievements."""
        got = []
        st, g = self.c.json('GET', '/api/deep-core')
        items = []
        if st == 200:
            runs = g.get('runs') or []
            if len(runs) >= 3 and all(r.get('credit') is not None for r in runs):
                items.append(('deep-core', g['day'], None))
            for r in g.get('rewards') or []:
                cl = r.get('claim') or {}
                if cl.get('state') not in ('confirmed', 'included'):
                    items.append(('deep-core', r.get('day'), cl.get('rewardId')))
        st, g = self.c.json('GET', '/api/crystal-run') if self.cfg.get('crystal_run', True) else (0, {})
        if st == 200:
            runs = g.get('runs') or []
            if len(runs) >= 3 and all(r.get('credit') is not None for r in runs):
                items.append(('crystal-run', g['day'], None))
            for r in g.get('rewards') or []:
                if (r.get('claim') or {}).get('state') not in ('confirmed', 'included'):
                    items.append(('crystal-run', r.get('day'), None))
        st, g = self.c.json('GET', '/api/crew-haul') if self.cfg.get('crew_haul', True) else (0, {})
        if st == 200:
            runs = g.get('runs') or []
            if len(runs) >= 3 and all(r.get('credit') is not None for r in runs) \
                    and any(r.get('credit') for r in runs):   # an idle round pays 0: nothing to claim
                items.append(('crew-haul', g['day'], None))
            for r in g.get('rewards') or []:
                if (r.get('claim') or {}).get('state') not in ('confirmed', 'included'):
                    items.append(('crew-haul', r.get('day'), None))
        st, wt = self.c.json('GET', '/api/word/today')
        if st == 200 and wt.get('status') == 'solved':
            items.append(('daily-word', wt.get('day'), None))     # today's solved word pays Credit at once
        st, w = self.c.json('GET', '/api/word/outstanding')
        for d in (w.get('days') or []) if st == 200 else []:
            day = d.get('day') if isinstance(d, dict) else d
            items.append(('daily-word', day, None))
        st, a = self.c.json('GET', '/api/achievements')
        for it in (a.get('items') or []) if st == 200 else []:
            if it.get('grade') is not None and it.get('completedAt') and it.get('state') not in ('progress', 'claimed') \
                    and it.get('claimState') not in ('confirmed', 'included'):
                # check-ins/digs/refined/registered pay Goods of a grade, the ore kind is chosen on the site
                self.log(f'достижение {it["id"]}: награда товаром {it.get("quantity")}× {("C", "B", "A", "S", "SS", "SSS")[it["grade"]]} — '
                         f'забери вручную (Materials → Collection), выбери руду с самым низким сортом')
                continue
            if it.get('completedAt') and it.get('claimState') not in ('confirmed', 'included') \
                    and not it.get('groupingBlocked') and it.get('state') not in ('progress', 'claimed'):
                items.append(('achievements', it['id'], None))
        seen, base, before = set(), None, getattr(self.c, 'claimed', 0)
        for service, label, rid in items:
            if (service, label) in seen or label is None:
                continue
            seen.add((service, label))
            if base is None:
                try:
                    m = Mine(self.c)
                    m.ready()
                    base = m.state.get('rewardEarned') or 0
                except Exception:
                    base = 0                  # no access to the mine: nothing to wait for
            ok, info = rewards.claim_credit(self.c, service, label)
            if ok:
                got.append(f'{service}:{label}')
                self.log(f'Credit забран: {service} {label} ({info})')
            elif info in ('failed', 'send_in_flight', 'confirming'):
                # the server holds an earlier failed claim and refuses a new one: no use retrying today
                self.stuck.add((service, label))
                self.log(f'Credit {service} {label}: завис на сервере ({info}) — попробую при следующем запуске')
            elif info not in ('already', 'nothing_to_claim', 'not_found', 'not_eligible', 'no_reward', 'too_early'):
                self.log(f'Credit {service} {label}: {info}')
                self.failed.add('rewards')
            time.sleep(1.5)
        if base:
            self.reward_target = base + getattr(self.c, 'claimed', 0) - before
        self.out['claims'] = self.out.get('claims', 0) + len(got)

    def votes(self):
        st, d = self.c.json('GET', '/api/vote/proposals')
        if st != 200:
            return
        for p in d.get('proposals') or []:
            if p.get('state') != 1 or p.get('myChoice') is not None or p.get('voted'):
                continue
            n = int(p.get('choiceCount') or len(p.get('choices') or []))
            if n <= 0:
                continue
            choice = random.randrange(n)
            ok, info = rewards.vote(self.c, p, choice)
            if not ok:
                self.log(f'голос «{p.get("title")}»: {info}')

    # ---------- referral (JV) ----------
    def referral(self):
        """Partner side: stand under the referral host once. Host side: take the day's Crew for active partners."""
        import json as _json, os as _os
        from .log import ROOT
        mark = _os.path.join(ROOT, 'state', 'jv_settled.json')
        try:
            settled = _json.load(open(mark, encoding='utf-8'))
        except Exception:
            settled = {}
        ref = str(self.cfg.get('referral') or '')
        me = self.acc.address.lower()
        st, jv = self.c.json('GET', '/my-mine/jv')
        if st != 200:
            return
        if ref and str(jv.get('invite')) != ref and me not in settled:
            st, r = self.c.json('POST', '/my-mine/jv/settle', {'ref': ref})
            stood = r.get('stood') if st == 200 else r.get('error') or st
            self.log(f'реферал: привязка к {ref} → {stood}')
            if stood in ('stood', 'already', 'self', 'closed'):
                settled[me] = stood
                _json.dump(settled, open(mark, 'w', encoding='utf-8'), indent=1)
        if not jv.get('open') or jv.get('tookToday') or not jv.get('owed'):
            return
        st, d = self.c.json('POST', '/my-mine/jv/claim', {})
        if st != 200 or not d.get('typedData'):
            self.log(f'реферальные Crew: {d.get("state") or d.get("error") or st}')
            if st != 200 and (d.get('state') or d.get('error')) not in ('nothing-owed', 'nothing_owed', 'took-today'):
                self.failed.add('referral')
            return
        td = d['typedData']
        sig = self.acc.sign_typed(td)
        msg = td['message']
        body = {'challenge': msg['challenge'], 'owedTo': str(msg.get('owedTo')), 'deadline': str(msg['deadline']),
                'userSig': sig}
        if d.get('activityId'):
            body['activityId'] = d['activityId']
        st, r = self.c.json('POST', '/my-mine/jv/claim/submit', body)
        if st != 200 and not r.get('pending'):
            self.log(f'реферальные Crew: submit {st} {r.get("error") or r}')
            return
        for _ in range(15):
            st, jv = self.c.json('GET', '/my-mine/jv')
            tr = (jv or {}).get('takeRelay') or {}
            if tr.get('state') in ('landed', 'included') or jv.get('tookToday'):
                break
            time.sleep(2)
        self.log(f'реферальные Crew: +{d.get("pays") or jv.get("taken")} (партнёров активно {jv.get("activePartnerCount")})')
        self.out['jv'] = d.get('pays') or jv.get('taken')

    def mark_failed(self, step, err):
        e = str(err)
        if any(x in e for x in ('503', 'unavailable', 'relayer_busy', 'busy', 'timeout', '502', '504')):
            self.failed.add(step)

    # ---------- Daily check-in from Quests (crewCheckin, gasless relay) ----------
    def crew_can_checkin(self):
        try:
            rpc = checkin.Rpc(None)
            r = rpc.call('eth_call', [{'to': CREW_CHECKIN, 'data': '0x' + checkin.sel('canCheckIn(address)')
                                       + checkin.addr_arg(self.acc.address)}, 'latest'])
            return bool(int(r, 16))
        except Exception:
            return None

    def crew_checkin(self):
        if self.crew_can_checkin() is False:
            return
        for attempt in range(2):
            ok, info = self.relay_claim('checkin')
            if ok:
                break
            if info in ('already_done', 'already_completed', 'not_open', 'window', 'locked', 'in_flight'):
                self.log(f'Daily check-in: {info}')
                return
            self.log(f'Daily check-in: {info} (попытка {attempt + 1})')
            time.sleep(8)
        else:
            self.failed.add('checkin_quest')
            return
        st, p = self.c.json('POST', '/api/checkin/participation-rewards', {'action': 'sync'})
        part = (p or {}).get('participation') or {}
        grants = part.get('grants') or []
        last = grants[-1] if grants else {}
        names = {0: 'Si', 1: 'Li', 2: 'RE'}
        ores = ', '.join(f'{o.get("count")}× {names.get(o.get("ore"), o.get("ore"))} {"CBA"[o.get("grade") or 0]}'
                         for o in last.get('ores') or [])
        credit = f' + {last["credit"]} Credit' if last.get('credit') else ''
        self.log(f'Daily check-in (задания): {info}; награда 7 дней, шаг {last.get("step")}'
                 f'{": " + ores if ores else ""}{credit}')
        self.out['checkin_quest'] = info

    def leftovers(self):
        """What is still open after the round, by the quests list and the chain: a reason for another pass."""
        todo = set(self.failed)
        d = self.quests() or {}
        for q in d.get('quests') or []:
            if q.get('state') != 'available':
                continue
            if self.ready(q):
                todo.add('quests')
            elif q['key'] in MINE_QUESTS and 'mine' in self.steps_on:
                todo.add('mine')
        if 'checkin_quest' in self.steps_on and self.crew_can_checkin():
            todo.add('checkin_quest')
        if 'rewards' in self.steps_on:
            # a Collection cell opened by the last refine may count a minute after the rewards step
            st, a = self.c.json('GET', '/api/achievements')
            for it in (a.get('items') or []) if st == 200 else []:
                if it.get('state') == 'available' and it.get('credit') and ('achievements', it['id']) not in self.stuck:
                    todo.add('rewards')
        # an unfinished check-in relay that is still confirming is not a reason
        return sorted(todo)

    def dismiss_failed(self):
        """Hides failed relay attempts from the site's Tasks list (the x on a card). Only called when the
        round left nothing undone, so everything those attempts were for has been done again since."""
        import datetime as _dt
        now = time.time()
        n = 0
        for a in self.activities():
            if a.get('status') != 'failed':
                continue
            try:
                t = _dt.datetime.fromisoformat(str(a.get('createdAt')).replace('Z', '+00:00')).timestamp()
            except ValueError:
                continue
            if now - t < 600:
                continue
            st, r = self.c.json('POST', f'/api/activities/{a["activityId"]}/dismiss', {})
            if st == 200:
                n += 1
            time.sleep(0.5)
        if n:
            self.log(f'убрал из Tasks старые неудачные попытки: {n}')

    def onchain_checkin(self):
        r = checkin.checkin(self.acc)
        if r:
            self.out['checkin'] = r

    # ---------- the round ----------
    def run(self):
        t0 = time.time()
        self.c.login()
        st, reg = self.c.json('GET', '/api/register/status')
        st, home = self.c.json('GET', '/api/home')
        if not reg.get('registered'):
            self.log('не зарегистрирован — нужен Telegram + email (register.py), пропуск')
            self.out['skip'] = 'not registered'
            return self.out
        self.c.json('POST', '/api/checkin/participation-rewards', {'action': 'sync'})
        steps = []
        if self.cfg.get('word', True):
            steps.append(('word', self.daily_word))
        # check-ins first: their ore and Credit (Welcome rewards, collected in Register) land before the mine
        # step, so the same pass refines/registers the ore and claimPay collects the Credit
        if self.cfg.get('onchain_checkin', True):
            steps.append(('checkin', self.onchain_checkin))
        if self.cfg.get('crew_checkin', True):
            steps.append(('checkin_quest', self.crew_checkin))
        if self.cfg.get('quests', True):
            steps.append(('quests', lambda: self.claim_quests(True)))
        # Deep Core and Credit rewards before the mine: the Market spends that Credit the same day
        if self.cfg.get('deep_core', True):
            steps.append(('deep_core', self.deep_core))
        if self.cfg.get('crystal_run', True):
            steps.append(('crystal_run', self.crystal_run))
        if self.cfg.get('crew_haul', True):
            steps.append(('crew_haul', self.crew_haul))
        if self.cfg.get('claim_rewards', True):
            steps.append(('rewards', self.claim_rewards))
        if home.get('mineHeld'):
            steps.append(('mine', self.mine))
            if self.cfg.get('claim_rewards', True):
                # refining opens Collection cells: their Credit (2.5k..50k) shows a few seconds later
                steps.append(('rewards2', self.claim_rewards))
        else:
            self.log('доступа к шахте нет (mineHeld=false) — без шахты')
        if self.cfg.get('vote', True):
            steps.append(('vote', self.votes))
        steps.append(('referral', self.referral))
        if self.cfg.get('quests', True):
            steps.append(('quests2', lambda: self.claim_quests(True)))
        for name, fn in steps:
            for attempt in range(2):
                try:
                    fn()
                    break
                except Blocked:
                    raise
                except Exception as e:
                    self.log(f'шаг {name}: {str(e)[:200]} (попытка {attempt + 1})')
                    if attempt == 1:
                        self.failed.add(name)
                    time.sleep(10)
        self.steps_on = {n for n, _ in steps}
        try:
            todo = self.leftovers()
        except Exception as e:
            todo = sorted(self.failed)
            self.log(f'проверка остатков: {str(e)[:120]}')
        if todo:
            self.out['todo'] = todo
        elif self.cfg.get('dismiss_failed', True):
            self.dismiss_failed()
        self.log(f'готово за {int(time.time() - t0)} с: {self.out}')
        return self.out
