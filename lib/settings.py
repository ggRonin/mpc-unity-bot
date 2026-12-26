"""settings.json next to run.py (created with defaults on first use)."""
import json
import os

from .log import ROOT

PATH = os.path.join(ROOT, 'settings.json')
DEFAULTS = {
    "auto_update": True,            # at start: update from GitHub if a newer version is there, then run
    "referral": "",                 # invite code: new accounts register under it, others bind to it in Ventures
    "threads": 6,                   # accounts played at the same time
    "spread_minutes": 60,           # each account starts at a random moment within this window after the reset
    "start_after_reset_minutes": 5, # the day turns at 00:00 UTC; start a little after it
    "dig": True,
    "refine": True,
    "claim_credit": True,
    "register_ore": True,           # register raw ore (pays Credit for 15 days; the ore leaves the pile)
    "register_max_grade": 0,        # register only the remainder (< 5 of a kind) of grades up to this (0 = C);
    "register_rare": True,          # register SS/SSS ore that has no batch of 5 (28125 / 140625 Credit each)
    "register_every_kind": True,    # keep at least one registration paying for each of Si/Li/RE
    "register_keep_low": 0,         # ...minus this many kept back. Bought ore and full batches are refined
    "pick_seam": True,              # dig the seam of the ore kind with the lowest Goods tier
    "two_carts": True,              # split the day's digs into two carts: twice the on-chain records
    "word": True,
    "quests": True,
    "link_quests": True,
    "pickaxe": True,                # buy pickaxe levels with Credit before the Market (better dig odds)
    "pickaxe_max_level": 3,         # up to this level: 2000 + 5000 + 12000 Credit (average payback ~6/13/27 days)
    "market": True,                 # buy ore with Credit for refining (highest affordable grade, batches of 5)
    "market_priority": [2, 0, 1],   # tie order (lowest Goods tier goes first): 2 Rare earth, 0 Silica, 1 Lithium
    "market_daily_budget": None,    # Credit a day for the Market (None: everything above market_keep_credit)
    "market_max_grade": 2,          # highest grade to buy: 0 C, 1 B, 2 A
    "market_keep_credit": 500,      # never go below this
    "deep_core": True,              # 3 Deep Core runs a day (up to 2000 Credit each)
    "deep_core_score": [17000, 20000],  # final score range of a run (10 points = 1 Credit, end bonus included)
    "crystal_run": True,            # 3 Crystal Run runs a day, 90 s each in real time (up to 2000 Credit each)
    "crystal_run_score": [19070, 20000],  # points to aim at, end bonus included (10 points = 1 Credit)
    "crew_haul": True,              # 3 Crew Haul rounds a day, 50 s each (quest +20 Crew at any Credit total)
    "claim_rewards": True,          # collect Credit: Deep Core, Daily Word, achievements
    "vote": True,                   # vote in open proposals (random choice)
    "onchain_checkin": True,        # Pre CheckIn on opBNB: one checkIn() tx a day (gas in opBNB BNB)
    "crew_checkin": True,           # Daily check-in from Quests (+Crew, 7-day rewards): gasless relay
    "recheck_done": True,           # a restart replays accounts already played today (only what is left)
    "recheck_spread_minutes": 10,   # ...spread over this many minutes (not all at the same moment)
    "retry_passes": 2,              # extra passes the same run while the server left something undone;
    "retry_minutes": 5,             # pause between them. What is still undone is retried on the next start
    "dismiss_failed": True,         # hide failed relay attempts from the site's Tasks list once all is done
}


def settings():
    d = dict(DEFAULTS)
    if os.path.exists(PATH):
        with open(PATH, encoding='utf-8') as f:
            d.update(json.load(f))
    else:
        with open(PATH, 'w', encoding='utf-8') as f:
            json.dump(DEFAULTS, f, indent=2, ensure_ascii=False)
    return d
