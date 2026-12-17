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

    def pick_seam(self, priority=(2, 0, 1)):
        """Before the first dig of the day: set the seam to the first ore kind of `priority` not yet refined to
        the top tier. Returns the ore picked, or None when the seam is already set or locked for the day."""
        s = self.state
        if s.get('veinLocked') or s.get('mined'):
            return None
        o = next((x for x in priority if self.best_tier(x) < MAX_TIER), priority[0])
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

    def register_marks(self, max_grade=0, keep_low=0):
        """Which raw ore to register. Registering pays 45*5^grade Credit over 15 days, a third of what the
        Market asks for the same ore, while 5 ore of a grade refine into a Good: so only the remainder that
        cannot make a batch of 5 is registered, and only grades <= max_grade (C by default). Ore bought for
        refining, or left over because a refine failed, never comes here. keep_low: units of each kind of
        those grades kept back anyway. At most one batch (20)."""
        marks = []
        for key, n in sorted((self.state.get('raw') or {}).items()):
            o, g = map(int, key.split(':'))
            if g > max_grade:
                continue
            take = max(0, n % REFINE_NEED - keep_low)
            marks += [{'t': 'markOre', 'ore': o, 'grade': g}] * take
        return marks[:ASSAY_BATCH]

    def register_ore(self, max_grade=0, keep_low=0):
        if (self.state.get('runs') or {}).get('assay', 0) >= ASSAY_RUNS:
            return 0
        room = ASSAY_BATCH - sum((self.state.get('batch') or {}).values())   # a batch may be half-marked already
        marks = self.register_marks(max_grade, keep_low)[:max(0, room)]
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

    def buy_plan(self, priority, budget, max_grade=MARKET_TOP_GRADE):
        """Ore to buy for refining: for the first kind in `priority` not at the top tier, the highest grade of
        which whole batches of 5 (with the ore of that grade already held) fit the budget and one order (20).
        Refining 5 ore of grade G gives a Good of tier G, and prices grow x5 a grade like the tiers do, so a
        higher grade costs the same per tier and skips days of step-ups."""
        raw = self.state.get('raw') or {}
        for o in priority:
            if self.best_tier(o) >= MAX_TIER:
                continue
            for g in range(max_grade, -1, -1):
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
        while (self.state.get('runs') or {}).get('ship', 0) < SHIP_RUNS:
            if self.state.get('hold'):
                o, g, n = None, None, sum(self.state['hold'].values())    # an order loaded earlier, never sent
            else:
                room = self.state.get('credit', 0) - keep
                if budget is not None:
                    room = min(room, budget)
                o, g, n = self.buy_plan(priority, room, max_grade)
                if not n:
                    break
                self.apply([{'t': 'loadHold', 'ore': o, 'grade': g}] * n)
            cost = sum(ore_price(int(k.split(':')[1])) * v for k, v in (self.state.get('hold') or {}).items())
            if not cost:
                break
            self.record({'t': 'sendShip'}, 'покупка руды')
            bought.append((o, g, n, cost))
            if budget is not None:
                budget -= cost
        return bought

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
