"""Crew Haul (rules 14): the site's 50-second winch game, ported 1:1 from its JS, plus a planner.

A round is a string of moves, one char per 50 ms tick, at most 1000 (50 s): '0' idle, '1' fire the winch
(only while aiming), '2' drop the held ore (only while reeling it in). The server gives a seed at start; the
board (ore deposits) is derived from it by the Renaiss verifiable draw (SHA-512), so a round is fully
determined by (seed, rules, moves). Each ore hauled all the way back to the surface powers a separate Credit
draw: copper 1-40, quartz 30-80, gold 80-150, deep gold 150-250. Rock and TNT are never collected; TNT jams
the reel for ~3 s. The planner searches for the move string that hauls the most valuable ore in time."""
import hashlib
import math

TICKS = 1000
RULES = 14

# ore -> (collision radius, reel-in speed per tick)
ORE = {
    'copper': (26, 21), 'quartz': (20, 23), 'gold': (36, 11),
    'deepGold': (39, 7), 'rock': (31, 8), 'tnt': (27, 0),
}
# ore -> Credit draw range; expected value used by the planner
RANGE = {'copper': (1, 40), 'quartz': (30, 80), 'gold': (80, 150), 'deepGold': (150, 250)}
EV = {o: (lo + hi) / 2 for o, (lo, hi) in RANGE.items()}
EV['rock'] = EV['tnt'] = 0.0


def collectable(ore):
    return ore not in ('rock', 'tnt')


# board dimensions per rules preset (1/2/3); preset 1 is the base the layouts are authored in
BASE = {'width': 1000, 'height': 650, 'pivotX': 500, 'pivotY': 130}
BOARDS = [BASE,
          {'width': 1120, 'height': 728, 'pivotX': 560, 'pivotY': 130},
          {'width': 1240, 'height': 806, 'pivotX': 620, 'pivotY': 130}]


def board_dims(slot):
    return BOARDS[slot - 1] if 1 <= slot <= 3 else BASE


# deposit layouts: rows of anchor points + the ore at each, in base coordinates
_K = [
    {'points': [(195, 266), (359, 231), (585, 205), (805, 268)],
     'ores': ['copper', 'quartz', 'rock', 'gold']},
    {'points': [(105, 333), (295, 352), (488, 302), (710, 343), (894, 350)],
     'ores': ['copper', 'quartz', 'gold', 'rock', 'gold']},
    {'points': [(175, 510), (338, 535), (544, 527), (737, 497), (882, 529)],
     'ores': ['copper', 'quartz', 'gold', 'rock', 'quartz']},
]
_N = [_K[0],
      {'points': _K[1]['points'], 'ores': ['copper', 'quartz', 'gold', 'tnt', 'gold']},
      {'points': _K[2]['points'], 'ores': ['copper', 'quartz', 'gold', 'tnt', 'quartz']}]
_S = [{'points': _K[0]['points'], 'ores': ['copper', 'rock', 'rock', 'quartz']},
      {'points': _K[1]['points'], 'ores': ['copper', 'quartz', 'rock', 'tnt', 'rock']},
      {'points': _K[2]['points'], 'ores': ['deepGold', 'deepGold', 'quartz', 'tnt', 'deepGold']}]


def _layout(slot):
    """Deposit layout for the round. The preset is the slot: 1 Shallow Seam, 2 Powder Room (TNT),
    3 Deep Lode (deep gold). The API's rules=14 is a protocol version, not the layout."""
    return _S if slot == 3 else _N if slot == 2 else _K


def draws(seed_hex, count):
    """The Renaiss verifiable draw: `count` floats in [0,1) from a 64-byte seed. SHA-512 of the 96-byte block
    (64 seed bytes, then a big-endian uint32 index at byte 92); 53 bits of the hash / 2**53."""
    s = bytearray(96)
    for i in range(64):
        s[i] = int(seed_hex[2 * i:2 * i + 2], 16)
    out = []
    for t in range(count):
        s[92] = (t >> 24) & 0xFF
        s[93] = (t >> 16) & 0xFF
        s[94] = (t >> 8) & 0xFF
        s[95] = t & 0xFF
        h = hashlib.sha512(bytes(s)).digest()
        hi = int.from_bytes(h[56:60], 'big') & 0x1FFFFF
        lo = int.from_bytes(h[60:64], 'big')
        out.append((hi * 0x100000000 + lo) / 0x20000000000000)
    return out


def board(seed_hex, slot):
    """List of deposits {id, ore, x, y} for the round, built exactly as the client's R(seed, slot)."""
    dims = board_dims(slot)
    scale = (dims['height'] - dims['pivotY']) / (BASE['height'] - BASE['pivotY'])
    rows = _layout(slot)
    need = sum(3 * len(r['points']) - 1 for r in rows)
    l = draws(seed_hex, need)
    out, i = [], 0
    for r in rows:
        ores = list(r['ores'])
        for e in range(len(ores) - 1, 0, -1):          # Fisher-Yates with the draw stream
            j = int(l[i] * (e + 1)); i += 1
            ores[e], ores[j] = ores[j], ores[e]
        for t, (px, py) in enumerate(r['points']):
            x = round(px * dims['width'] / BASE['width']) + int(43 * l[i]) - 21; i += 1
            y = dims['pivotY'] + round((py - BASE['pivotY']) * scale) + int(29 * l[i]) - 14; i += 1
            out.append({'id': len(out), 'ore': ores[t], 'x': x, 'y': y})
    return out


def angle_of(r):
    """Aim angle (degrees) at sweep counter r: a triangle wave between -72 and +72."""
    t = (r + 36) % 144
    return ((t if t <= 72 else 144 - t) - 36) * 2


def _max_dist(angle, dims):
    rad = angle * math.pi / 180
    a = abs(math.sin(rad))
    return min((dims['pivotX'] - 31) / max(.001, a), (dims['height'] - dims['pivotY'] - 48) / math.cos(rad))


def _hit(deposits, present, angle, start, end, dims):
    """Nearest deposit the ray (at `angle`) meets between distances `start` and `end`. Returns (id, dist)."""
    rad = angle * math.pi / 180
    lx, ly = math.sin(rad), math.cos(rad)       # unit ray direction from the pivot
    best = None
    d = end
    for dep in deposits:
        if dep['id'] not in present:
            continue
        ex, ey = dep['x'] - dims['pivotX'], dep['y'] - dims['pivotY']
        along = ex * lx + ey * ly
        perp = ex * ly - ey * lx
        u = ORE[dep['ore']][0] + 8
        if abs(perp) >= u:
            continue
        h = math.sqrt(u * u - perp * perp)
        m = max(start, along - h)
        if along + h < start or m > d or (best is not None and m == d):
            continue
        best = dep['id']; d = m
    return (best, d) if best is not None else None


class Rig:
    """One round's winch simulation. deposits/dims are fixed; state advances a tick per step()."""
    __slots__ = ('deps', 'dims', 'tick', 'r', 'angle', 'distance', 'phase', 'held_id', 'present',
                 'collected', 'jam_until')

    def __init__(self, deposits, dims):
        self.deps = deposits
        self.dims = dims
        self.tick = 0
        self.r = 0
        self.angle = angle_of(0)
        self.distance = 44.0
        self.phase = 'aim'
        self.held_id = None
        self.present = frozenset(d['id'] for d in deposits)
        self.collected = ()
        self.jam_until = 0

    def copy(self):
        c = Rig.__new__(Rig)
        for k in Rig.__slots__:
            setattr(c, k, getattr(self, k))
        return c

    def valid(self, mv):
        return mv == '0' or (mv == '1' and self.phase == 'aim') \
            or (mv == '2' and self.phase == 'in' and self.held_id is not None)

    def step(self, press1, press2):
        o = self.tick + 1
        self.tick = o
        if self.phase == 'aim':
            if press1:
                self.phase = 'out'
            else:
                self.r += 1
                self.angle = angle_of(self.r)
        elif self.phase == 'out':
            md = _max_dist(self.angle, self.dims)
            end = min(md, self.distance + 36)
            hit = _hit(self.deps, self.present, self.angle, self.distance, end, self.dims)
            if hit:
                hid, hd = hit
                self.distance = hd
                self.present = self.present - {hid}
                ore = self.deps[hid]['ore']
                if ore == 'tnt':
                    self.phase = 'jam'
                    self.jam_until = o + 60
                else:
                    self.held_id = hid
                    self.phase = 'in'
            else:
                self.distance = end
                if end == md:
                    self.phase = 'in'
        elif self.phase == 'jam':
            self.distance = max(44.0, self.distance - 45)
            if o >= self.jam_until:
                self.phase = 'aim'
        else:   # 'in'
            if press2 and self.held_id is not None:
                self.held_id = None
            speed = ORE[self.deps[self.held_id]['ore']][1] if self.held_id is not None else 32
            self.distance = max(44.0, self.distance - speed)
            if self.distance == 44.0:
                self.phase = 'aim'
                if self.held_id is not None:
                    ore = self.deps[self.held_id]['ore']
                    if collectable(ore):
                        self.collected = self.collected + (ore,)
                    self.held_id = None
        return self

    def value(self):
        return sum(EV[o] for o in self.collected)

    def key(self):
        return (self.phase, self.r % 144, int(self.distance), self.held_id, self.present, self.jam_until)


def replay(seed_hex, moves, slot):
    """Run a move string the way the server would; returns the finished Rig (collected ore, etc.)."""
    rig = Rig(board(seed_hex, slot), board_dims(slot))
    for mv in moves:
        if not rig.valid(mv):
            break
        rig.step(mv == '1', mv == '2')
    return rig


def _score(rig):
    """Rank a state: collected value, most of a grab-in-progress, and valuable ore still on the board."""
    v = rig.value()
    if rig.held_id is not None:
        v += 0.7 * EV[rig.deps[rig.held_id]['ore']]
    v += 0.1 * sum(EV[d['ore']] for d in rig.deps if d['id'] in rig.present)
    return v


def plan(seed_hex, slot, beam=300):
    """Beam search for a 1000-char move string that hauls the most valuable ore. Returns (moves, final Rig)."""
    start = Rig(board(seed_hex, slot), board_dims(slot))
    front = [(start, [])]
    for _ in range(TICKS):
        nxt, seen = [], {}
        for rig, hist in front:
            if rig.phase == 'aim':
                options = (('0', False, False), ('1', True, False))
            elif rig.phase == 'in' and rig.held_id is not None:
                options = (('0', False, False), ('2', False, True))
            else:
                options = (('0', False, False),)
            for mv, p1, p2 in options:
                c = rig.copy()
                c.step(p1, p2)
                k = c.key()
                sc = _score(c)
                if k in seen and seen[k][0] >= sc:
                    continue
                seen[k] = (sc, c, hist + [mv])
        ranked = sorted(seen.values(), key=lambda e: -e[0])[:beam]
        front = [(c, h) for _, c, h in ranked]
    best, hist = max(front, key=lambda e: e[0].value())
    moves = ''.join(hist)
    moves = moves[:TICKS] + '0' * (TICKS - len(moves))
    return moves, best
