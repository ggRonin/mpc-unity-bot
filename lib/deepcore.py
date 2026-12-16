"""Deep Core (rules 4): the site's runner game, ported 1:1 from its JS, plus a planner that plays it.

The server gives a seed per run; the client sends the run as a string of button states, one base-32
digit per 50 ms tick (bits: 1 left, 2 right, 4 accelerate, 8 break, 16 boost), at most 1800 ticks.
The server replays the string, so a run is fully determined by (seed, moves).
Credit = min(2000, score // 10); reaching tick 1800 with lava still behind adds 3000 points."""
import random

M32 = 0xFFFFFFFF
TICKS = 1800
TICK_MS = 50
VALUES = (0, 40, 85, 160, 60, 120)


def i32(x):
    x &= M32
    return x - (1 << 32) if x & 0x80000000 else x


def imul(a, b):
    return i32((a & M32) * (b & M32))


def credit(score):
    return min(2000, score // 10)


def points(cell, combo, accel, fever):
    v = (VALUES[cell] + 5 * combo + 20 * bool(accel)) * (2 if fever else 1)
    return -(-v // 3)


_rows = {}


def row(seed, t):
    key = (seed, t)
    r = _rows.get(key)
    if r is not None:
        return r
    st = [(i32(seed) ^ imul(t, 0x9e3779b1)) & M32]

    def a(n):
        st[0] = (imul(st[0], 1664525) + 0x3c6ef35f) & M32
        return (st[0] * n) >> 32

    n = [0, 0, 0, 0, 0]
    o = [0, 1, 2, 3, 4]

    def s(val):
        n[o.pop(a(len(o)))] = val
    if t > 3:
        s(5)
        if t > 24 and a(3):
            s(5)
    l = (t - 4) // 11
    i = ((imul(i32(seed) ^ l, 0x9e3779b1) & M32) >> 31) if l > 0 else 0
    s(4 if t == 4 + 11 * l + i else (3 if a(4) == 0 else 2))
    s(1)
    if o and a(4):
        s(1)
    r = tuple(n)
    if len(_rows) > 200000:
        _rows.clear()
    _rows[key] = r
    return r


class State:
    __slots__ = ('seed', 'active', 'tick', 'depth', 'lane', 'gap', 'stun', 'boost', 'charges', 'guard', 'cooldown',
                 'combo', 'heat', 'fever', 'score', 'previous', 'contact', 'taken', 'previousTaken', 'olderTaken',
                 'collected', 'rowPoints', 'steer', 'chg')

    def __init__(self, seed):
        self.seed = seed
        self.active = False
        self.tick = self.depth = 0
        self.lane = 2
        self.gap = 100
        self.stun = self.boost = 0
        self.charges = 1
        self.guard = self.cooldown = self.combo = self.heat = self.fever = self.score = self.previous = 0
        self.contact = self.taken = self.previousTaken = self.olderTaken = self.collected = self.rowPoints = 0
        self.steer = 0
        self.chg = 0      # planner only: how often the input changed (fewer = more human-like)

    def copy(self):
        c = State.__new__(State)
        for k in State.__slots__:
            setattr(c, k, getattr(self, k))
        return c

    def over(self):
        return not self.gap or self.tick >= TICKS

    def speed(self):
        t = 13 + self.tick // 300 + (4 if self.previous & 4 else 0)
        return 2 * t if self.boost else t

    def contact_row(self):
        r = round_half_up(self.depth / 180)
        if not r or abs(180 * r - self.depth) > 56:
            return
        if self.contact != r:
            if not self.collected:
                self.combo = 0
            self.olderTaken = self.previousTaken
            self.previousTaken = self.taken
            self.contact = r
            self.collected = self.rowPoints = self.taken = 0
        bit = 1 << self.lane
        if self.taken & bit:
            return
        n = row(self.seed, r)[self.lane]
        if not n:
            return
        if n == 5 and not self.guard and not self.boost and not self.fever:
            self.taken |= bit
            self.stun = 30
            self.combo = self.heat = 0
            return
        if not self.active:
            return
        self.taken |= bit
        perfect = not self.boost and n == 5 and self.guard >= 10
        if (not self.boost and n == 4) or perfect:
            self.charges = min(2, self.charges + 1)
        self.combo = min(10, self.combo + 1)
        self.collected += 1
        s = points(n, self.combo, self.previous & 4, self.fever)
        self.score += s
        self.rowPoints += s
        if (not self.boost and self.collected > 1) or perfect:
            self.gap = min(100, self.gap + 5)
        if self.collected == 1 and n != 5 and not self.boost and not self.fever:
            self.heat += 1
            if self.heat == 8:
                self.fever = 80
                self.heat = 0

    def step(self, t):
        if self.over():
            return
        self.tick += 1
        if t:
            self.active = True
        a = t & ~self.previous
        self.previous = t
        n = (1 if t & 2 else 0) - (1 if t & 1 else 0)
        if n and ((a & 3) or self.tick >= self.steer):
            self.lane = max(0, min(4, self.lane + n))
            self.steer = self.tick + 2
        if self.guard:
            self.guard -= 1
        if self.cooldown:
            self.cooldown -= 1
        if self.boost:
            self.boost -= 1
        if self.fever:
            self.fever -= 1
        if a & 16 and self.charges and not self.boost:
            self.charges -= 1
            self.boost = 30
            self.stun = 0
        if a & 8 and not self.cooldown:
            self.stun = 0
            self.guard = 14
            self.cooldown = 70
        if self.tick == TICKS:
            self.score += 3000
            return
        if self.stun:
            self.stun -= 1
            self.gap -= 1
        else:
            if self.boost and self.boost % 3 == 0:
                self.gap = min(100, self.gap + 1)
            self.contact_row()
            if self.stun:
                self.stun -= 1
                self.gap -= 1
            else:
                self.depth += self.speed()
                self.contact_row()
        s = 20 if self.tick < 600 else 9 if self.tick < 1200 else 5 if self.tick < 1600 else 3
        if not self.fever and self.tick % s == 0:
            self.gap -= 1
        self.gap = max(0, self.gap)


def round_half_up(x):
    # JS Math.round: halves go up
    import math
    return math.floor(x + 0.5)


DIGITS = '0123456789abcdefghijklmnopqrstuv'


def encode(moves):
    return ''.join(DIGITS[m] for m in moves)


def replay(seed, moves):
    s = State(seed)
    for m in moves:
        if s.over():
            break
        s.step(m)
    return s


# ---------------- planner ----------------
# Actions: lane move (-1/0/+1) x accelerate x break x boost, but only a sensible subset.
ACTIONS = [0, 1, 2, 4, 5, 6, 8, 9, 10, 16, 17, 18, 20]


def _value(s, target):
    # score up to the target (no point going far past the Credit cap), keep lava away, few input changes
    sc = min(s.score, target) - 0.3 * max(0, s.score - target)
    v = sc + 10 * s.gap + 25 * s.charges + 4 * s.combo + s.depth * 0.02 - 3 * s.chg
    if not s.gap:
        v -= 100000
    if s.fever:
        v += 40
    return v


def plan(seed, beam=20, target=None, seed_rng=None):
    """Beam search over ticks. Aims at `target` points before the end bonus (3000 is added at tick 1800).
    Returns (moves list, final state)."""
    if target is None:
        target = random.randint(18500, 23000)
    rng = random.Random(seed if seed_rng is None else seed_rng)
    start = State(seed)
    frontier = [(start, [])]
    best_done = None
    for tick in range(TICKS):
        cand = []
        for s, hist in frontier:
            if s.over():
                cand.append((s, hist))
                continue
            seen = set()
            for a in ACTIONS:
                c = s.copy()
                if a != s.previous:
                    c.chg += 1
                c.step(a)
                key = (c.lane, c.depth, c.gap, c.score, c.boost, c.guard, c.charges, c.previous & 4)
                if key in seen:
                    continue
                seen.add(key)
                cand.append((c, hist + [a] if False else (hist, a)))
        # dedupe by full-ish state, keep the best
        scored = []
        uniq = {}
        for c, h in cand:
            k = (c.lane, c.depth, c.gap, c.score, c.boost, c.guard, c.cooldown, c.charges, c.combo, c.fever,
                 c.taken, c.previous, c.stun, c.heat)
            if k in uniq:
                continue
            uniq[k] = 1
            scored.append((_value(c, target) + rng.random() * 0.01, c, h))
        scored.sort(key=lambda x: -x[0])
        frontier = [(c, h) for _, c, h in scored[:beam]]
        if all(c.over() for c, _ in frontier):
            break
    s, h = max(frontier, key=lambda x: x[0].score)
    moves = []
    while isinstance(h, tuple):
        h, a = h
        moves.append(a)
    moves.reverse()
    return moves, s


def plan_range(seed, lo=17000, hi=20000, tries=7):
    """A run that survives to the end with a final score (bonus included) inside [lo, hi].
    The planner overshoots its target by a varying amount, so the target is corrected run by run.
    Returns (moves, state); if no try lands in range, the surviving one closest to the range."""
    want = random.randint(lo + 300, hi - 300)
    target = want - 3000 - 3500
    best = None

    def miss(s):
        if s.tick < TICKS:
            return 10 ** 9
        return 0 if lo <= s.score <= hi else min(abs(s.score - lo), abs(s.score - hi))
    for _ in range(tries):
        moves, s = plan(seed, target=max(1000, target))
        if best is None or miss(s) < miss(best[1]):
            best = (moves, s)
        if miss(s) == 0:
            break
        if s.tick < TICKS:
            target += 1500                    # died: collecting more also keeps the lava back
        else:
            target += want - s.score
    return best
