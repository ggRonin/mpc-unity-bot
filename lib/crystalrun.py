"""Crystal Run (rules 4, protocol 2): the site's 90 s runner, its physics ported 1:1 from the JS, plus a player.

A run is a string of moves, one digit per 50 ms tick, at most 1800: 0 nothing, 1 left, 2 right, 3 jump, 4 slide.
The track comes in pieces: the server reveals `rowSeeds` a few rows ahead and takes the moves 20 at a time under a
short lease, in real time, so the run is planned chunk by chunk from what is known so far.
Credit = min(2000, score // 10); surviving all 1800 ticks adds 3000 points."""
import math
import random
import time
import uuid

M32 = 0xFFFFFFFF
TICKS = 1800
TICK_S = 0.05
CHUNK = 20
RULES = 4
PROTOCOL = 2
HAZARDS = ('timber', 'cart', 'stalactite')
POWERS = ('MAGNET', 'FIRE', 'DRILL')


class TrackUnknown(Exception):
    """The move needs a row the server has not revealed yet."""


_rows = {}


def row(seed, t):
    """Row t of the track: (hazard lane, ore lane, ore kind 0..3, what stands there)."""
    key = (seed, t)
    r = _rows.get(key)
    if r is not None:
        return r
    st = (seed ^ (t * 0x9e3779b1)) & M32

    def rnd(n):
        nonlocal st
        st = (st * 1664525 + 0x3c6ef35f) & M32
        return (st * n) >> 32
    lane, ore_lane, o, kind = rnd(3) - 1, rnd(3) - 1, rnd(100), HAZARDS[rnd(3)]
    if t < 3:
        kind = ''
    elif t % 9 == 0:
        kind = POWERS[(t // 9 - 1) % 3]
    elif t % 30 >= 24:
        kind = 'magma'
    elif t % 7 == 0:
        kind = 'giant' if t % 2 == 0 else 'slam'
    r = (lane, ore_lane, 0 if o < 55 else 1 if o < 81 else 2 if o < 97 else 3, kind)
    if len(_rows) > 50000:
        _rows.clear()
    _rows[key] = r
    return r


class State:
    __slots__ = ('active', 'tick', 'distance', 'x', 'lane', 'jump', 'slide', 'danger', 'magnet', 'fire', 'drill',
                 'score', 'combo', 'caught', 'dodges', 'ore', 'inputs')

    def __init__(self):
        for k in State.__slots__:
            setattr(self, k, 0)

    def copy(self):
        c = State.__new__(State)
        for k in State.__slots__:
            setattr(c, k, getattr(self, k))
        return c

    def over(self):
        return bool(self.caught) or self.tick >= TICKS

    def key(self):
        return (self.distance, self.x, self.lane, self.jump, self.slide, self.danger, self.magnet, self.fire,
                self.drill, self.score, self.combo, self.caught)

    def step(self, move, track):
        """One tick. `track(t)` gives row t (raises TrackUnknown before the state is of any use)."""
        if self.over():
            return
        self.tick += 1
        if move:
            self.active = 1
            self.inputs += 1
        if move == 1:
            self.lane = max(-1, self.lane - 1)
        elif move == 2:
            self.lane = min(1, self.lane + 1)
        if not self.jump and not self.slide:
            if move == 3:
                self.jump = 16
            elif move == 4:
                self.slide = 15
        d = 220 * self.lane - self.x
        self.x += max(-63, min(63, d))
        a = self.distance
        self.distance = b = a + math.floor(min(165, 55 + 45e-5 * a) * (1.45 if self.fire else 1))
        last = max(1, (b + 300) // 1300)
        for t in range(max(1, last - 1), last + 1):
            lane, ore_lane, ore, kind = track(t)
            for r in (-300, -100, 0, 100):
                if self.caught:
                    break
                if not a < 1300 * t + r <= b:
                    continue
                if r:
                    if self.active and (self.magnet or (abs(self.x - 220 * ore_lane) < 85
                                                        and (self.jump < 3 or self.jump > 13))):
                        self.ore += 1
                        self.combo += 1
                        self.score += (40 + 25 * ore) * min(5, 1 + self.combo // 10)
                    continue
                hit = (abs(self.x - (110 if lane >= 0 else -110)) < 210 if kind == 'giant'
                       else abs(self.x - 220 * lane) < 110)
                if not hit:
                    if kind in ('slam', 'giant'):
                        self.dodges += 1
                elif kind == 'MAGNET':
                    self.magnet = 201
                elif kind == 'FIRE':
                    self.fire = 121
                elif kind == 'DRILL':
                    self.drill = 301
                elif kind:
                    if kind in ('timber', 'slam') and 3 <= self.jump <= 14:
                        if kind == 'slam':
                            self.dodges += 1
                    elif kind == 'stalactite' and self.slide:
                        pass
                    elif self.fire or self.drill:
                        self.score += 20 * self.active
                    elif self.danger or kind in ('giant', 'slam'):
                        self.caught = 1
                    else:
                        self.danger = 81
                        self.combo = 0
        for k in ('jump', 'slide', 'magnet', 'fire', 'drill', 'danger'):
            v = getattr(self, k)
            if v:
                setattr(self, k, v - 1)
        if self.active and self.tick == TICKS and not self.caught:
            self.score += 3000


def tracker(row_seeds, seed=None):
    """row_seeds: {row number: seed} as the server sends them. Without any, the run's own seed makes the track."""
    known = {int(k): int(v) for k, v in (row_seeds or {}).items()}

    def track(t):
        if t in known:
            return row(known[t], t)
        if known or seed is None:
            raise TrackUnknown(t)
        return row(seed, t)
    return track


def replay(moves, track):
    s = State()
    for m in moves:
        if s.over():
            break
        s.step(int(m), track)
    return s


def _value(s, goal, start_inputs):
    """Stay alive, follow the pace of points, few key presses, be in the middle lane. The magnet takes every ore
    for 10 s and throws the score far over the goal, so it is avoided like the ore above the pace."""
    if s.caught:
        return -1e9 + s.tick
    pace = goal * s.tick / TICKS
    v = min(s.score, pace) - 2 * max(0, s.score - pace) - 20 * max(0, s.score - goal)
    return v - 4000 * bool(s.danger) - 15 * s.magnet + 0.1 * (s.fire + s.drill) \
        - 4 * (s.inputs - start_inputs) - 5 * abs(s.lane)


def plan(state, track, goal, horizon=70, beam=48):
    """Beam search over the known track. Returns the best moves found (shorter than `horizon` when the track
    or the run ends sooner)."""
    base = state.inputs
    front = [(state, None)]
    for depth in range(min(horizon, TICKS - state.tick)):
        seen, nxt = set(), []
        try:
            for s, h in front:
                if s.caught:
                    continue
                busy = s.jump or s.slide
                for m in (0, 1, 2) if busy else (0, 1, 2, 3, 4):
                    if (m == 1 and s.lane < 0) or (m == 2 and s.lane > 0):
                        continue
                    c = s.copy()
                    c.step(m, track)
                    k = c.key()
                    if k in seen:
                        continue
                    seen.add(k)
                    nxt.append((_value(c, goal, base), len(nxt), c, (h, m)))
        except TrackUnknown:
            break
        if not nxt:
            break
        nxt.sort(key=lambda e: (-e[0], e[1]))
        # keep every lane/jump/slide posture alive in the beam: the best score alone may stand before a wall
        keep, per = [], {}
        for v, _, c, h in nxt:
            p = (c.lane, bool(c.jump), bool(c.slide))
            if per.get(p, 0) < beam // 4:
                per[p] = per.get(p, 0) + 1
                keep.append((c, h))
                if len(keep) >= beam:
                    break
        front = keep
    s, h = max(front, key=lambda e: _value(e[0], goal, base))
    if beam < 400 and (s.caught or s.danger > state.danger):
        # every way found gets hurt: look wider before accepting it
        return plan(state, track, goal, horizon, beam * 3)
    moves = []
    while h is not None:
        h, m = h
        moves.append(m)
    return moves[::-1]


class RunError(Exception):
    pass


MAX_PAID = 20000        # a run pays 2000 Credit at most


def goal_for(lo, hi):
    """Points to collect before the 3000 end bonus. A run ends from ~200 points under the goal to just over it,
    and points above MAX_PAID are paid as MAX_PAID, so a range up to it may aim slightly higher."""
    top = hi + 100 if hi >= MAX_PAID else hi
    return random.randint(min(lo + 200, top), top) - 3000


def play(c, game, score_range=(19070, 20000)):
    """Plays the open run of `game` (an /api/crystal-run answer with `current`) in real time, like the site:
    reserve a lease with the first move, then commit 20 moves per second, each commit naming the next lease.
    Returns the last answer of the server."""
    lo, hi = score_range
    goal = goal_for(lo, hi)
    slot = game['current']['slot']
    base = {'slot': slot, 'wallet': game['wallet'], 'day': game['day'], 'rules': RULES, 'protocol': PROTOCOL}
    seeds = {}

    def post(moves, checkpoint, until):
        """The same checkpoint again on a network/server failure while its lease lives."""
        delay = 0.7
        while True:
            err = None
            try:
                st, d = c.json('POST', '/api/crystal-run', {**base, 'moves': moves, 'checkpoint': checkpoint})
            except Exception as e:
                st, d, err = 0, {}, e
            if st == 200:
                return d
            if (st and st < 500) or time.time() + delay > until:
                raise RunError(f'{st} {d.get("error") or err or ""}'.strip())
            time.sleep(delay)
            delay = min(delay * 2, 3)

    while True:
        cur = game.get('current')
        if not cur or cur.get('slot') != slot:
            return game
        seeds.update(cur.get('rowSeeds') or {})
        track = tracker(seeds, cur.get('seed'))
        done = cur.get('moves') or ''
        state = replay(done, track)
        lease = cur.get('lease') or {}
        got = time.time()
        if state.over():
            return game
        moves = plan(state, track, goal)
        if not moves:
            raise RunError(f'трасса неизвестна на тике {state.tick}')
        if not lease.get('id'):
            time.sleep(random.uniform(0.6, 1.5))
            game = post(done + str(moves[0]), {'kind': 'reserve', 'id': str(uuid.uuid4())}, time.time() + 15)
            continue
        part = moves[:CHUNK]
        after = state.copy()
        for i, m in enumerate(part):
            after.step(m, track)
            if after.over():
                part = part[:i + 1]
                break
        # the site never commits before these ticks could have been played: lease start + 50 ms a tick
        left = lease.get('remaining', 0) / 1000
        ready = got + max(0, left - 11) + len(part) * TICK_S
        time.sleep(max(0, ready - time.time()) + random.uniform(0.02, 0.12))
        check = {'kind': 'commit', 'id': lease['id']}
        if not after.over():
            check['nextId'] = str(uuid.uuid4())
        game = post(done + ''.join(map(str, part)), check, got + left - 1)
