"""Crystal Run (rules 5, protocol 3): the site's real-time runner, its physics ported 1:1 from the JS, plus a player.

A run is a string of moves, one digit per 50 ms tick: 0 nothing, 1 left, 2 right, 3 jump, 4 slide. Since rules 5
the run has NO 1800-tick end — it goes until the dragon catches you (or you choose to stop); passing tick 1800
still adds a one-off 3000 points. Credit = min(2000, score // 10), so the goal is to collect ~20000 points and
then end the run before being caught.
The track comes in pieces: the server reveals `rowSeeds` a sliding window of rows ahead and takes the moves 20 at
a time under a short lease, in real time. Protocol 3 sends only the new chunk plus its `offset` (the committed
tick) and a `terrainThrough` (the furthest row seed already held); the server answers with a `snapshot` of the
committed state and more row seeds (`rowSeedsFrom`). The run is finished by committing the last chunk with no
`nextId`: the server then returns no `current` and credits the run."""
import math
import random
import time
import uuid

M32 = 0xFFFFFFFF
BONUS_TICK = 1800                 # surviving to this tick adds a one-off 3000 points
HARD_CAP = 6000                   # safety bound for replay/planning (the run has no real tick limit now)
TICK_S = 0.05
CHUNK = 20
RULES = 5
PROTOCOL = 3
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
        return bool(self.caught) or self.tick >= HARD_CAP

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
        if self.active and self.tick == BONUS_TICK and not self.caught:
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


_SNAP = ('active', 'tick', 'distance', 'x', 'lane', 'jump', 'slide', 'danger', 'magnet', 'fire', 'drill',
         'score', 'combo', 'caught', 'dodges')


def state_from_snapshot(snap):
    """Rebuild the run's State from the server's committed snapshot, so a run can be planned (and resumed)
    without replaying the whole move string — protocol 3 never sends the moves back, only this snapshot."""
    s = State()
    for k in _SNAP:
        if k in snap:
            setattr(s, k, snap[k])
    s.ore = sum(snap.get('ores') or [])
    s.inputs = 0
    return s


def crash(state, track, cap=400):
    """Moves that get the runner caught as fast as possible, to finalize the run (a rules-5 run is credited
    only when caught). Greedily builds danger and runs into a hazard; stops at the catch."""
    s = state.copy()
    moves = []
    for _ in range(cap):
        if s.caught:
            break
        best = None
        for m in (0, 1, 2, 3, 4):
            c = s.copy()
            try:
                c.step(m, track)
            except TrackUnknown:
                continue
            sc = (1e9 if c.caught else 0) + (1000 if c.danger else 0) - c.score * 1e-4
            if best is None or sc > best[0]:
                best = (sc, m, c)
        if best is None:
            break
        moves.append(best[1])
        s = best[2]
    return moves


def _value(s, goal, start_inputs):
    """Stay alive first, then collect points up to the goal (no reward past it), with few key presses and in the
    middle lane. The magnet takes every ore for 10 s and overshoots the goal, so it is mildly avoided. With no
    1800-tick end, surviving longer is itself worth a little (more chances to collect before stopping)."""
    if s.caught:
        return -1e9 + s.tick
    v = min(s.score, goal) - 20 * max(0, s.score - goal)
    return v + 1.5 * s.tick - 4000 * bool(s.danger) - 12 * s.magnet + 0.1 * (s.fire + s.drill) \
        - 4 * (s.inputs - start_inputs) - 5 * abs(s.lane)


def plan(state, track, goal, horizon=70, beam=48):
    """Beam search over the known track. Returns the best moves found (shorter than `horizon` when the track
    or the run ends sooner)."""
    base = state.inputs
    front = [(state, None)]
    for depth in range(min(horizon, HARD_CAP - state.tick)):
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


MAX_TICK = HARD_CAP - 120     # stop and bank the score well before the planning bound


def goal_for(lo, hi):
    """Points to collect, bonus included, before stopping. A plan ends from a little under the goal to just over
    it, and points above MAX_PAID are paid as MAX_PAID, so a range up to it may aim slightly higher."""
    top = hi + 100 if hi >= MAX_PAID else hi
    return random.randint(min(lo + 200, top), top)


def play(c, game, score_range=(19070, 20000)):
    """Plays the open run of `game` (an /api/crystal-run answer with `current`) in real time, like the site
    (protocol 3): reserve a lease with the first move, then commit 20 moves at a time, each commit carrying the
    new chunk, its `offset` (committed tick), `terrainThrough` (furthest row seed held) and the next lease id.
    With rules 5 the run has no tick end: it is finished on purpose once the target score is reached by sending
    the last chunk with no `nextId`, which makes the server credit the run. Returns the last server answer."""
    target = goal_for(*score_range)       # final score to reach (bonus included)
    goal = max(1000, target - 3000)       # points to collect before the one-off 1800-tick bonus
    slot = game['current']['slot']
    base = {'slot': slot, 'wallet': game['wallet'], 'day': game['day'], 'rules': RULES, 'protocol': PROTOCOL}
    seeds = {}

    def post(chunk, offset, checkpoint, until, through):
        """Commit a chunk; repeat the same checkpoint on a network/5xx failure while its lease still lives."""
        body = {**base, 'moves': chunk, 'offset': offset, 'checkpoint': checkpoint}
        if through is not None:
            body['terrainThrough'] = through
        delay = 0.7
        while True:
            err = None
            try:
                st, d = c.json('POST', '/api/crystal-run', body)
            except Exception as e:
                st, d, err = 0, {}, e
            if st == 200:
                return d
            if st == 409:                  # lost the lease / out of step: resync from the server's snapshot
                st2, d2 = c.json('GET', '/api/crystal-run')
                if st2 == 200:
                    return d2
            if (st and st < 500) or time.time() + delay > until:
                raise RunError(f'{st} {d.get("error") or err or ""}'.strip())
            time.sleep(delay)
            delay = min(delay * 2, 3)

    while True:
        cur = game.get('current')
        if not cur or cur.get('slot') != slot:
            return game                    # no current -> the run is finished and credited
        seeds.update({int(k): int(v) for k, v in (cur.get('rowSeeds') or {}).items()})
        track = tracker(seeds)
        snap = cur.get('snapshot') or {}
        state = state_from_snapshot(snap)
        if state.caught:
            return game                    # already over (credited)
        offset = snap.get('tick', 0)
        lease = cur.get('lease') or {}
        got = time.time()
        through = max(seeds) if seeds else None
        # enough points banked (or near the safety bound): stop collecting and get caught to finalize the run
        finishing = state.score >= target or state.tick >= MAX_TICK
        moves = crash(state, track) if finishing else plan(state, track, goal)
        if not moves:
            if finishing:
                return game                # cannot reach the track to crash; leave it, the server resets it
            raise RunError(f'трасса неизвестна на тике {state.tick}')
        if not lease.get('id'):            # reserve a lease with the first move
            time.sleep(random.uniform(0.6, 1.5))
            game = post(str(moves[0]), offset, {'kind': 'reserve', 'id': str(uuid.uuid4())}, time.time() + 15, through)
            continue
        part = moves[:CHUNK]
        after = state.copy()
        caught = False
        for i, m in enumerate(part):
            after.step(m, track)
            if after.caught:
                part = part[:i + 1]
                caught = True
                break
        # the site never commits before these ticks could have been played: lease start + 50 ms a tick
        left = lease.get('remaining', 0) / 1000
        ready = got + max(0, left - 11) + len(part) * TICK_S
        time.sleep(max(0, ready - time.time()) + random.uniform(0.02, 0.12))
        check = {'kind': 'commit', 'id': lease['id']}
        if not caught:                     # a next lease id means "more to come"; the catch ends the run
            check['nextId'] = str(uuid.uuid4())
        game = post(''.join(map(str, part)), offset, check, got + left - 1, through)
