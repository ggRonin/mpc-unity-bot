"""Daily Word solver (5 letters, 6 guesses; marks hit / near / miss).

Each account gets its own word (checked: same day, different answers), so guesses and marks are kept per
account in state/word/<day>_<addr>.json. Words the site rejects as invalid are shared in state/word/<day>.json."""
import json
import os
import threading
from collections import Counter

from .log import ROOT

DATA = os.path.join(ROOT, 'data')
DIR = os.path.join(ROOT, 'state', 'word')
os.makedirs(DIR, exist_ok=True)
_lock = threading.Lock()
_words = None


def words():
    global _words
    if _words is None:
        def rd(n):
            try:
                with open(os.path.join(DATA, n), encoding='utf-8') as f:
                    return [w.strip().lower() for w in f if len(w.strip()) == 5 and w.strip().isalpha()]
            except FileNotFoundError:
                return []
        common = rd('words_common.txt')
        allw = rd('words_all.txt')
        _words = (common, sorted(set(allw) | set(common)))
    return _words


def marks_for(guess, answer):
    res = ['miss'] * 5
    left = Counter()
    for i in range(5):
        if guess[i] == answer[i]:
            res[i] = 'hit'
        else:
            left[answer[i]] += 1
    for i in range(5):
        if res[i] != 'hit' and left[guess[i]] > 0:
            res[i] = 'near'
            left[guess[i]] -= 1
    return res


def _path(day, who=None):
    return os.path.join(DIR, f'{day}_{who.lower()}.json' if who else f'{day}.json')


def _read(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {'answer': None, 'tried': {}, 'invalid': []}


def load_day(day, who):
    with _lock:
        d = _read(_path(day, who))
        d['invalid'] = sorted(set(d.get('invalid', [])) | set(_read(_path(day)).get('invalid', [])))
        return d


def record(day, word, marks=None, answer=None, invalid=False, who=None):
    word = word.lower()
    answer = answer.lower() if answer else None
    with _lock:
        if invalid:
            g = _read(_path(day))
            g['invalid'] = sorted(set(g.get('invalid', [])) | {word})
            with open(_path(day), 'w', encoding='utf-8') as f:
                json.dump(g, f)
            return
        d = _read(_path(day, who))
        if marks:
            d['tried'][word] = marks
            if all(m == 'hit' for m in marks):
                d['answer'] = word
        if answer:
            d['answer'] = answer
        with open(_path(day, who), 'w', encoding='utf-8') as f:
            json.dump(d, f)


def candidates(constraints, pool):
    return [w for w in pool if all(marks_for(g, w) == m for g, m in constraints.items())]


def _score(cands):
    freq = Counter()
    pos = [Counter() for _ in range(5)]
    for w in cands:
        for ch in set(w):
            freq[ch] += 1
        for i, ch in enumerate(w):
            pos[i][ch] += 1
    return freq, pos


def next_guess(day, own_guesses, who):
    """own_guesses: [(word, marks)] already made by this account today. Returns the word to try next."""
    d = load_day(day, who)
    if d.get('answer'):
        return d['answer'].lower()
    constraints = dict(d['tried'])
    for w, m in own_guesses:
        constraints[w.lower()] = m
    invalid = set(d.get('invalid', []))
    common, allw = words()
    cands = [w for w in candidates(constraints, common) if w not in invalid]
    if not cands:
        cands = [w for w in candidates(constraints, allw) if w not in invalid]
    if not cands:
        return None
    if len(cands) <= 2:
        return cands[0]
    # pick the candidate covering the most frequent unknown letters (positions weigh a bit)
    freq, pos = _score(cands)
    used = set(constraints)

    def sc(w):
        return sum(freq[c] for c in set(w)) + 0.5 * sum(pos[i][c] for i, c in enumerate(w))
    best = max((w for w in cands if w not in used), key=sc, default=cands[0])
    return best
