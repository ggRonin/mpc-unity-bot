"""My Mine over plain HTTP (protocol 11), the same requests the site makes.

The server keeps the run (state, move log, revision); the client sends intents:
  POST /my-mine/run   {action:"ready"}                              -> state, revision, drawIndex, anchor (last day)
  POST /my-mine/draw  {intent, index, revision, commandId}          -> a move with server draws (dig, day turn, refine)
  POST /my-mine/record {revision, commandId, move, moveIndex}       -> typed data (opBNB 204) to sign
  POST /my-mine/record/submit {moveIndex, userSig, expectedRecord, activityId}"""
import time
import uuid

from .log import log

PROTOCOL = 11
H = {'x-mpc-run-protocol': str(PROTOCOL)}
DIG_COST = 3            # Crew per dig (2 on a power-save day)
DIG_COST_SAVE = 2
CYCLE_DAYS = 3
CART_BATCH = 100
REFINE_NEED = 5
ASSAY_RUNS = 2
ASSAY_BATCH = 20
SHIP_RUNS = 2
SHIP_BATCH = 20
MAX_TIER = 5
MARKET_TOP_GRADE = 2          # the Market sells grades C, B, A
REGISTER_DAYS = 15            # a registered ore pays 1/15 of 45*5^grade a day, then it is gone
RARE_GRADE = 4                # SS and up: 5 of a kind never come together, registering one pays 28k / 140k Credit
# Credit to reach each pickaxe level (site: 663681.f). A level moves dig odds from C to A/S/SS/SSS
# (bonus share 0.06, 0.13, 0.21, 0.30 ... 1.0 of +2.4% A, +0.35% S, +0.15% SS, +~0.22% SSS)
PICKAXE_COST = [0, 2000, 5000, 12000, 25000, 50000, 90000, 150000, 240000, 360000, 550000]


def ore_price(grade):
    return 3 * 45 * 5 ** grade      # Credit per unit in the Market (3x what registering it pays)


class MineError(Exception):
    pass


def utc_day():
    return int(time.time() // 86400)


class Mine:
    def __init__(self, client):
        self.c = client
        self.acc = client.acc
        self.run = None

    def log(self, msg):
        log(self.acc.tag, msg)

    TRANSIENT = ('accounting-unavailable', 'draw-unavailable', 'unavailable', 'run_settlement_pending')

    def api(self, path, body, headers=H, tries=7, safe=True):
        """POST to the mine API. The server's accounting back end drops ~1 request in 6 with
        503 accounting-unavailable (and 202 run_settlement_pending while it catches up): one such answer
        used to abort a whole refine/register/claim. Retries them with a growing pause.
        safe=False (record/submit) retries only an explicit 503, which means the request was not taken."""
        st, d = 0, {}
        for attempt in range(tries):
            st, d = self.c.json('POST', path, body, headers=headers)
            err = d.get('error') if isinstance(d, dict) else None
            # 'accounting-unavailable' (503, or 409 on submit) means the server did not take the request
            busy = (st == 503 or (safe and st in (502, 504)) or err in ('accounting-unavailable', 'draw-unavailable')
                    or (st == 202 and err == 'run_settlement_pending'))
            if not busy or attempt == tries - 1:
                break
            time.sleep(min(20, 3 + attempt * 3))
        return st, d

    @property
    def state(self):
        return (self.run or {}).get('state') or {}

    def ready(self):
        st, d = self.api('/my-mine/run', {'action': 'ready', 'useExistingAllowance': False,
                                          'registrationView': 'summary'})
        if st == 202 and d.get('error') == 'run_settlement_pending':
            raise MineError(f'run_settlement_pending ({d.get("pendingReason")})')
        if st != 200 or d.get('protocol') != PROTOCOL:
            raise MineError(f'run: {st} {d.get("error") or d}')
        self.run = d
        return d

    def draw(self, intent, index=None):
        if not self.run:
            self.ready()
        if intent.get('t') != 'mine':
            self.wait_settled()
        st, d = 0, {}
        for attempt in range(4):
            body = {'intent': intent, 'index': self.run['drawIndex'] if index is None else index,
                    'registrationView': 'summary', 'revision': self.run['revision'], 'commandId': str(uuid.uuid4())}
            st, d = self.api('/my-mine/draw', body)
            if st == 503 and d.get('retryable'):
                time.sleep(3)
                continue
            if st == 409 and d.get('error') in ('run_changed', 'stale_revision') and attempt < 3:
                # the run moved on: a record (e.g. the cart just sent) is still landing on opBNB. Wait until
                # every record is confirmed, take the new revision and try again
                time.sleep(3)
                self.ready()
                self.wait_settled(timeout=150)
                continue
            break
        if st != 200:
            err = d.get('error')
            if err in ('run_changed', 'day-sync-required'):
                self.ready()
            raise MineError(f'draw {intent.get("t")}: {st} {err or d}')
        if d.get('run'):
            self.run = d['run']
        else:
            self.ready()
        return d

    # ---------- day turn ----------
    def day_turns(self):
        """Turns the run over every UTC day since the last one it saw (as the site does on load)."""
        today = utc_day()
        anchor = self.run.get('anchor')
        if not isinstance(anchor, int) or anchor >= today:
            return 0
        days = list(range(anchor + 1, today + 1))[-366:]
        st, att = self.api('/my-mine/attend', {'days': [d - 1 for d in days]}, headers=None)
        acted = (att.get('acted') or {}) if st == 200 else {}
        n = 0
        for d in days:
            self.draw({'t': 'dayTurn', 'count': 1, 'actedOutside': bool(acted.get(str(d - 1))),
                       'cycleDays': CYCLE_DAYS, 'day': d, 'cartPolicy': 2, 'traitPolicy': 2, 'goodsPolicy': 1},
                      index=10 ** 9 + d)
            n += 1
        self.ready()
        self.log(f'шахта: новый день ({n})')
        return n

    # ---------- digs ----------
    def dig_cost(self):
        return DIG_COST_SAVE if self.state.get('powerSave') else DIG_COST

    def digs_possible(self):
        s = self.state
        cost = self.dig_cost()
        crew = s.get('energy', 0) + s.get('freeDigs', 0) * cost
        by_crew = crew // cost
        by_cap = s.get('dayCap', 20) - s.get('mined', 0)
        by_cart = CART_BATCH - len(s.get('pending', []))
        runs_left = 2 - (s.get('runs') or {}).get('cart', 0)
        if runs_left <= 0:
            return 0
        return max(0, min(by_crew, by_cap, by_cart))

    def finish_pending_draw(self):
        """A draw the server prepared but never committed (an outage mid-dig) blocks the next ones with
        503 accounting-unavailable until it is replayed with the very same intent."""
        p = (self.run or {}).get('pendingDraw')
        if not p or p.get('t') != 'mine':
            return 0
        intent = {'t': 'mine', 'count': len(p.get('draws') or []) or 1, 'cartPolicy': p.get('cartPolicy', 2),
                  'traitPolicy': p.get('traitPolicy', 2), 'goodsPolicy': p.get('goodsPolicy', 1)}
        d = self.draw(intent)
        n = len(((d.get('move') or {}).get('draws')) or [])
        self.log(f'шахта: дописал зависшую копку ({n})')
        return n

    def breadth_order(self, priority=(2, 0, 1), planned=None):
        """Ore kinds by the highest Goods tier made so far, lowest first (ties: `priority`). Collection pays
        for every (ore, tier) Goods cell discovered (3/6/9/12/15/18 cells: 2.5k..50k Credit) and each tier costs
        x5 the one below, so all three kinds go up a tier before any goes further; that also wakes all three
        traits. `planned` adds ore already bought today (ore -> grade)."""
        planned = planned or {}
        tiers = {o: max(self.best_tier(o), planned.get(o, -1)) for o in priority}
        left = [o for o in priority if tiers[o] < MAX_TIER] or list(priority)
        return sorted(left, key=lambda o: (tiers[o], priority.index(o)))

    def pick_seam(self, priority=(2, 0, 1)):
        """Before the first dig of the day: set the seam (60% of dug ore) to the kind with the lowest Goods tier
        (breadth_order). Returns the ore picked, or None when the seam is already set or locked for the day."""
        s = self.state
        if s.get('veinLocked') or s.get('mined'):
            return None
        o = self.breadth_order(priority)[0]
        if s.get('vein') == o:
            return None
        # one try only: if the server does not take it, the day is dug on the current seam
        self.wait_settled()
        st, d = self.api('/my-mine/run', {'action': 'apply', 'revision': self.run['revision'],
                                          'commandId': str(uuid.uuid4()), 'moves': [{'t': 'pickSeam', 'ore': o}],
                                          'registrationView': 'summary'})
        if st != 200:
            self.ready()
            raise MineError(f'pickSeam: {st} {d.get("error") or d}')
        if d.get('protocol') == PROTOCOL and d.get('state'):
            self.run = d
        else:
            self.ready()
        return o if self.state.get('vein') == o else None

    def dig(self, n):
        d = self.draw({'t': 'mine', 'count': n, 'cartPolicy': 2, 'traitPolicy': 2, 'goodsPolicy': 1})
        return len(((d.get('move') or {}).get('draws')) or [])

    # ---------- on-chain records ----------
    def wait_settled(self, timeout=120):
        """The server refuses new records and selections (run_changed) while an earlier record is still
        landing on opBNB: wait until every record of the run is confirmed."""
        t0 = time.time()
        while True:
            busy = [r for r in (self.run or {}).get('records') or [] if r.get('state') not in ('confirmed', 'failed')]
            if not busy or time.time() - t0 > timeout:
                return not busy
            time.sleep(4)
            self.ready()

    def record(self, move, what):
        """Prepares a record of `move`, signs it and submits it. Returns the submit answer.
        Moves with server draws (refine) carry their draw index."""
        if not self.run:
            self.ready()
        self.wait_settled()
        idx = self.run['moveCount']
        body = {'revision': self.run['revision'], 'commandId': str(uuid.uuid4()), 'move': move, 'moveIndex': idx}
        if 'randomIndex' in move:
            body['drawIndex'] = move['randomIndex']
        d = {}
        changed = 0
        for attempt in range(40):
            st, d = self.api('/my-mine/record', body)
            if st == 200 and d.get('state') == 'in_flight' and d.get('submitted') is False:
                time.sleep(1)
                continue
            if st == 409 and d.get('error') == 'run_changed' and changed < 5:
                # the previous record is still landing: wait, take the new revision, prepare again
                changed += 1
                time.sleep(5 + 3 * changed)
                self.ready()
                idx = self.run['moveCount']
                body.update({'revision': self.run['revision'], 'commandId': str(uuid.uuid4()), 'moveIndex': idx})
                continue
            break
        if st != 200:
            raise MineError(f'{what}: record {st} {d.get("error") or d}')
        if d.get('state') == 'in_flight':
            raise MineError(f'{what}: уже отправляется (activity {d.get("activityId")})')
        td = d.get('typedData')
        if not td:
            raise MineError(f'{what}: нет данных для подписи {d}')
        if int(td['message'].get('deadline', 0)) <= time.time():
            raise MineError(f'{what}: подпись просрочена')
        sig = self.acc.sign_typed(td)
        row = d.get('row') or {}
        expected = {k: row.get(k) for k in ('challenge', 'moveIndex', 'kind', 'count', 'dataHash', 'deadline',
                                            'energyUsed', 'creditEarned', 'creditSpent', 'goods', 'digCount',
                                            'recordDay')} if row else None
        sub = {'moveIndex': idx, 'userSig': sig, 'expectedRecord': expected}
        if d.get('activityId'):
            sub['activityId'] = d['activityId']
        st2, r = self.api('/my-mine/record/submit', sub, safe=False)
        if st2 != 200:
            raise MineError(f'{what}: submit {st2} {r.get("error") or r}')
        self.ready()
        return r

    def send_cart(self):
        r = self.record({'t': 'settle', 'crewSettlement': self.state.get('crewSettlement', 2)}, 'тележка')
        return r

    # ---------- refine / credit ----------
    def refine_targets(self):
        s = self.state
        t = []
        for key, n in (s.get('raw') or {}).items():
            o, g = map(int, key.split(':'))
            if n >= REFINE_NEED:
                t.append({'kind': 'ore', 'o': o, 'k': g})
        groups = {}
        for p in s.get('prod') or []:
            if not p.get('consumed'):
                groups[(p['o'], p['tier'])] = groups.get((p['o'], p['tier']), 0) + 1
        for (o, tier), n in groups.items():
            if n >= REFINE_NEED and tier < 5:
                t.append({'kind': 'up', 'o': o, 'k': tier})
        return t

    def refine(self):
        targets = self.refine_targets()
        if not targets:
            return None
        d = self.draw({'t': 'refineAll', 'feedPolicy': 2, 'count': 20, 'targets': targets,
                       'goodsPolicy': 1, 'refinePolicy': 2})
        if not d.get('committed', True):
            # the draw only prepares the refine: it lands as a signed record (opBNB, gasless)
            self.record(d['move'], 'refine')
        return targets

    def finish_pending(self):
        """A refine drawn earlier but never recorded blocks the run: record it now."""
        pd = (self.run or {}).get('pendingDraw')
        if pd and pd.get('t') in ('refineAll', 'refineOre', 'refineUp'):
            self.record(pd, 'refine (незавершённый)')
            return True
        return False

    # ---------- registration (assay) and pay ----------
    def apply(self, moves):
        """Selection moves (markOre, loadHold...) that change the run without a record.
        Right after a record the server may answer run_changed for a while: wait and retry."""
        st, d = 0, {}
        self.wait_settled()
        for attempt in range(6):
            if attempt:
                time.sleep(5 + 3 * attempt)
                self.ready()
            st, d = self.api('/my-mine/run', {'action': 'apply', 'revision': self.run['revision'],
                                                         'commandId': str(uuid.uuid4()), 'moves': moves,
                                                         'registrationView': 'summary'}, headers=H)
            if st == 409 and d.get('error') == 'run_changed':
                continue
            break
        if st != 200:
            raise MineError(f'apply {moves[0].get("t")}: {st} {d.get("error") or d}')
        if d.get('protocol') == PROTOCOL and d.get('state'):
            self.run = d
        else:
            self.ready()
        return d

    def registrations(self, day=None):
        """Registered ore still paying on `day` (or due to start): {ore: {'count', 'a_day', 'ends'}} where `ends`
        is the last UTC day the kind pays if nothing more is registered."""
        day = utc_day() if day is None else day
        s = self.state
        out = {}
        for a in (s.get('assets') or []) + ((s.get('registrationSummary') or {}).get('groups') or []):
            last = a['from'] + REGISTER_DAYS - 1
            if last < day:
                continue
            r = out.setdefault(a['o'], {'count': 0, 'a_day': 0, 'ends': 0})
            n = a.get('count', 1)
            r['count'] += n
            r['a_day'] += n * 45 * 5 ** a['g'] / REGISTER_DAYS
            r['ends'] = max(r['ends'], last)
        return out

    def register_marks(self, max_grade=0, keep_low=0, rare=True, every_kind=True):
        """Which raw ore to register. Registering pays 45*5^grade Credit over 15 days, a third of what the
        Market asks for the same ore, while 5 ore of a grade refine into a Good: so only the remainder that
        cannot make a batch of 5 is registered, and only grades <= max_grade (C by default). Ore bought for
        refining, or left over because a refine failed, never comes here. keep_low: units of each kind of
        those grades kept back anyway. At most one batch (20).
        rare: SS/SSS that do not make a batch of 5 are registered too (first in the batch).
        every_kind: a kind with nothing paying after today gets one unit registered (C, else B), so that each of
        Si/Li/RE always has a registration running."""
        marks = []
        raw = self.state.get('raw') or {}
        if rare:
            for key, n in sorted(raw.items(), key=lambda kv: -int(kv[0].split(':')[1])):
                o, g = map(int, key.split(':'))
                if g >= RARE_GRADE and g > max_grade:
                    marks += [{'t': 'markOre', 'ore': o, 'grade': g}] * (n % REFINE_NEED)
        for key, n in sorted((self.state.get('raw') or {}).items()):
            o, g = map(int, key.split(':'))
            if g > max_grade:
                continue
            take = max(0, n % REFINE_NEED - keep_low)
            marks += [{'t': 'markOre', 'ore': o, 'grade': g}] * take
        if every_kind:
            covered = set(self.registrations(utc_day() + 1)) | {m['ore'] for m in marks}
            covered |= {int(k.split(':')[0]) for k, n in (self.state.get('batch') or {}).items() if n}
            for o in {0, 1, 2} - covered:
                g = next((g for g in (0, 1) if raw.get(f'{o}:{g}', 0) > 0), None)
                if g is not None:
                    marks.insert(0, {'t': 'markOre', 'ore': o, 'grade': g})
        return marks[:ASSAY_BATCH]

    def register_ore(self, max_grade=0, keep_low=0, rare=True, every_kind=True):
        if (self.state.get('runs') or {}).get('assay', 0) >= ASSAY_RUNS:
            return 0
        room = ASSAY_BATCH - sum((self.state.get('batch') or {}).values())   # a batch may be half-marked already
        marks = self.register_marks(max_grade, keep_low, rare, every_kind)[:max(0, room)]
        if marks:
            self.apply(marks)
        n = sum((self.state.get('batch') or {}).values())
        if not n:
            return 0
        self.record({'t': 'handOver', 'day': utc_day()}, 'регистрация руды')
        return n

    # ---------- market (ship) ----------
    def best_tier(self, o):
        tiers = [p['tier'] for p in self.state.get('prod') or [] if p.get('o') == o and not p.get('consumed')]
        return max(tiers) if tiers else -1

    def buy_plan(self, priority, budget, max_grade=MARKET_TOP_GRADE, planned=None):
        """Ore to buy for refining. Kind: the lowest Goods tier first (breadth_order). Grade: the next tier that
        kind has not made yet (never skip a Collection cell), at most `max_grade`; if 5 of it do not fit the
        budget, the highest grade that does (it steps up later). Whole batches of 5 with the ore of that grade
        already held, one order (20) at most. 5 ore of grade G make a Good of tier G and prices grow x5 a grade
        like the tiers, so Credit per tier is the same whichever grade is bought."""
        raw = self.state.get('raw') or {}
        planned = planned or {}
        for o in self.breadth_order(priority, planned):
            top = max(self.best_tier(o), planned.get(o, -1))
            if top >= MAX_TIER:
                continue
            for g in range(min(max_grade, top + 1), -1, -1):
                can = min(SHIP_BATCH, budget // ore_price(g))
                have = raw.get(f'{o}:{g}', 0)
                n = can - (have + can) % 5
                if n > 0:
                    return o, g, n
        return None, None, 0

    def buy_ore(self, priority=(2, 0, 1), budget=None, keep=500, max_grade=MARKET_TOP_GRADE):
        """Buys ore for refining from the Credit above `keep` (and within `budget` if set).
        Returns [(ore, grade, units, credit spent)]."""
        bought = []
        planned = {}
        while (self.state.get('runs') or {}).get('ship', 0) < SHIP_RUNS:
            if self.state.get('hold'):
                o, g, n = None, None, sum(self.state['hold'].values())    # an order loaded earlier, never sent
            else:
                room = self.state.get('credit', 0) - keep
                if budget is not None:
                    room = min(room, budget)
                o, g, n = self.buy_plan(priority, room, max_grade, planned)
                if not n:
                    break
                if n >= 5:
                    planned[o] = max(planned.get(o, -1), g)
                self.apply([{'t': 'loadHold', 'ore': o, 'grade': g}] * n)
            cost = sum(ore_price(int(k.split(':')[1])) * v for k, v in (self.state.get('hold') or {}).items())
            if not cost:
                break
            self.record({'t': 'sendShip'}, 'покупка руды')
            bought.append((o, g, n, cost))
            if budget is not None:
                budget -= cost
        return bought

    # ---------- pickaxe ----------
    def pickaxe(self):
        """{'level', 'balance', 'purchasesOpen', 'last'} or None."""
        st, d = self.c.json('GET', '/my-mine/pickaxe')
        return d if st == 200 and isinstance(d, dict) and 'level' in d else None

    def upgrade_pickaxe(self, max_level=3, keep=500):
        """Buys pickaxe levels one by one up to `max_level` while the Credit above `keep` pays for them.
        The upgrade is an order signed by the wallet (no gas): prepare -> sign typed data -> submit, then the
        level is polled. Returns the level reached, or None when nothing was bought."""
        reached = None
        while True:
            p = self.pickaxe()
            if not p or not p.get('purchasesOpen'):
                return reached
            level = int(p.get('level') or 0)
            last = p.get('last') or {}
            if level >= min(max_level, len(PICKAXE_COST) - 1) or last.get('state') == 'pending':
                return reached
            target = level + 1
            cost = PICKAXE_COST[target]
            if int(p.get('balance') or 0) - cost < keep:
                return reached
            self.wait_settled()
            st, d = self.api('/my-mine/pickaxe', {'action': 'prepare', 'target': target})
            if st != 200 or not d.get('orderId') or not d.get('typedData'):
                raise MineError(f'pickaxe prepare: {st} {d.get("error") or d}')
            td = d['typedData']
            amount = int(td.get('message', {}).get('amount', -1))
            if d.get('fromLevel') != level or amount != cost:
                raise MineError(f'pickaxe: цена {amount} / уровень {d.get("fromLevel")} не совпали с {cost} / {level}')
            sig = self.acc.sign_typed(td)
            st, r = self.api('/my-mine/pickaxe', {'action': 'submit', 'orderId': d['orderId'], 'signature': sig},
                             safe=False)
            if st != 200 and r.get('error') not in ('order_pending', 'send_in_flight'):
                raise MineError(f'pickaxe submit: {st} {r.get("error") or r}')
            t0 = time.time()
            while time.time() - t0 < 180:
                time.sleep(6)
                p = self.pickaxe()
                if p and int(p.get('level') or 0) >= target:
                    break
            else:
                self.log(f'кирка: уровень {target} ещё подтверждается')
                return reached
            reached = target
            self.log(f'кирка: уровень {target} за {cost} Credit')
            self.ready()

    def wait_rewards(self, target, timeout=150):
        """Credit claimed a moment ago (Deep Core, Crystal Run...) reaches the mine with a delay: wait until its
        running total of rewards is at `target`, or the Market and the pickaxe would miss that Credit today."""
        t0 = time.time()
        while (self.state.get('rewardEarned') or 0) < target:
            if time.time() - t0 > timeout:
                return False
            time.sleep(6)
            self.ready()
        return True

    def owed(self):
        s = self.state
        return bool(s.get('assets') or (s.get('registrationSummary') or {}).get('count')
                    or s.get('participationCreditDue')) and s.get('paidThrough', 0) < utc_day()

    def claim_credit(self):
        if not self.owed():
            return None
        before = self.state.get('credit', 0)
        self.record({'t': 'claimPay', 'day': utc_day()}, 'Credit')
        return self.state.get('credit', 0) - before
