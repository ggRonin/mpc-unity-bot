"""MPC Unity (app.globalmpc.tech) daily bot.

    python run.py                 today's round for all accounts, then exit (start it once a day yourself)
    python run.py 1 5 7           only these accounts
    python run.py force           play every account again today (ignores the day's done list)
    python run.py loop            stay running: play every day at a random moment after the reset
    options: --spread MIN (0 = all at once), --threads N, --no-update (skip the GitHub version check)

Settings: settings.json (threads, spread_minutes, headless, steps on/off, referral code).
A restart walks every account again and does only what the site still offers for today (recheck_done);
accounts already played today start within recheck_spread_minutes (10), the rest get the usual spread."""
import asyncio
import datetime as dt
import json
import os
import random
import sys
import time

from lib import accounts, http, net
from lib.bot import Bot
from lib.http import Blocked, SiteDown
from lib.log import ROOT, log
from lib.settings import settings

DONE_DIR = os.path.join(ROOT, 'state', 'done')
os.makedirs(DONE_DIR, exist_ok=True)


def utc_day(t=None):
    return int((t or time.time()) // 86400)


def done_path(day):
    return os.path.join(DONE_DIR, f'{day}.json')


def load_done(day):
    try:
        with open(done_path(day), encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def mark_done(day, acc, result):
    d = load_done(day)
    d[acc.address.lower()] = {'n': acc.n, 'at': time.strftime('%H:%M:%S'), 'result': result}
    with open(done_path(day), 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, indent=1)


async def play_once(acc, day, sem):
    """One round of the account. Returns its result, or None when it could not be played."""
    async with sem:
        for attempt in range(3):
            await asyncio.to_thread(net.wait_online, acc.tag)
            if utc_day() != day:
                log(acc.tag, 'день сменился — круг перенесён на новый день')
                return None
            try:
                ok = await asyncio.to_thread(http.ensure_proxy, acc)
                if not ok:
                    log(acc.tag, 'нет рабочего прокси, жду 10 мин')
                    await asyncio.sleep(600)
                    continue
                return await asyncio.to_thread(lambda: Bot(acc).run())
            except Blocked as e:
                log(acc.tag, f'{e}: меняю прокси')
                try:
                    await asyncio.to_thread(lambda: http.ensure_proxy(acc, swap=True))
                except SiteDown:
                    pass      # the next attempt sees it too and waits
            except SiteDown as e:
                log(acc.tag, f'{e} — прокси не трогаю' + (', жду 10 мин' if attempt < 2 else ''))
                if attempt < 2:
                    await asyncio.sleep(600)
            except Exception as e:
                if net.is_network_error(e) and not net.online():
                    log(acc.tag, 'пропал интернет — повторю, когда он вернётся')
                    continue
                log(acc.tag, f'круг не удался: {str(e)[:200]} (попытка {attempt + 1}/3)')
                await asyncio.sleep(60 * (attempt + 1))
        log(acc.tag, 'сегодня не получилось — следующая попытка в новый день')
        return None


async def play(acc, day, sem, cfg):
    """Plays the account; while the server left something undone (503, relayer busy, quests still claimable),
    comes back for another pass later the same day."""
    passes = int(cfg.get('retry_passes', 6))
    gap = float(cfg.get('retry_minutes', 20))
    for n in range(passes + 1):
        result = await play_once(acc, day, sem)
        if result is None:
            return
        mark_done(day, acc, result)
        todo = result.get('todo')
        if not todo:
            return
        left = (day + 1) * 86400 - time.time()
        if n == passes or left < gap * 60 + 600:
            log(acc.tag, f'осталось недоделанным: {", ".join(todo)} — повторов больше не будет')
            return
        log(acc.tag, f'осталось: {", ".join(todo)} — повторный проход через {int(gap)} мин ({n + 1}/{passes})')
        await asyncio.sleep(gap * 60 * random.uniform(0.85, 1.25))


async def round_for(accs, day, cfg, spread_min, threads, force=False):
    done = {} if force else load_done(day)
    played = {a.address.lower() for a in accs if a.address.lower() in done}
    if cfg.get('recheck_done', True):
        # a restart walks every account again: each step looks at what the site still has for today (a server
        # failure, a new quest, a changed rule) and skips what is done
        todo = list(accs)
    else:
        # only an account whose round left something undone is played again on a restart
        todo = [a for a in accs if a.address.lower() not in done or (done[a.address.lower()].get('result') or {}).get('todo')]
    if not todo:
        log('run', f'день {day}: все аккаунты уже отыграны')
        return
    sem = asyncio.Semaphore(threads)
    # accounts played today: a short spread (recheck_spread_minutes), so they do not act all at the same moment
    re_min = min(spread_min, float(cfg.get('recheck_spread_minutes', 10)))
    plan = sorted(((random.uniform(0, (re_min if a.address.lower() in played else spread_min) * 60), a)
                   for a in todo), key=lambda x: x[0])
    if played:
        log('run', f'день {day}: {len(played)} акк. уже играли сегодня — проверю, что ещё можно сделать '
                   f'(разброс 0–{re_min:g} мин)')
    fresh = len(todo) - len(played & {a.address.lower() for a in todo})
    log('run', f'день {day}: {len(todo)} акк., потоков {threads}'
               + (f', новые — разброс 0–{spread_min} мин' if fresh else ''))
    for delay, a in plan:
        log('run', f'  {a.tag} старт через {int(delay // 60)} мин {int(delay % 60)} с')
    t0 = time.time()

    async def delayed(delay, a):
        await asyncio.sleep(max(0, t0 + delay - time.time()))
        await play(a, day, sem, cfg)
    await asyncio.gather(*(delayed(d, a) for d, a in plan))
    d = load_done(day)
    full = sum(1 for a in accs if a.address.lower() in d and not (d[a.address.lower()].get('result') or {}).get('todo'))
    log('run', f'день {day}: готово полностью {full}/{len(accs)}')


def arg(name, default=None, cast=str):
    if name in sys.argv:
        return cast(sys.argv[sys.argv.index(name) + 1])
    return default


async def main():
    cfg = settings()
    threads = arg('--threads', cfg['threads'], int)
    spread = arg('--spread', cfg['spread_minutes'], float)
    args = sys.argv[1:]
    loop = 'loop' in args
    picked = [int(x) for i, x in enumerate(args) if x.isdigit() and (i == 0 or args[i - 1] not in ('--spread', '--threads'))]
    accs = [a for a in accounts.load() if not picked or a.n in picked]
    if not accs:
        sys.exit('нет аккаунтов: создай accounts.txt по образцу accounts.example.txt')
    log('run', f'аккаунтов: {len(accs)}')
    if not http.can_solve():
        from lib import checkpoint
        reason = checkpoint.unready_reason() if checkpoint else 'модуль решателя не загрузился'
        log('run', f'⚠ решатель Vercel-чекпойнта ВЫКЛЮЧЕН: {reason}. '
                   f'Прокси за проверкой (почти все) работать не будут.')
    net.wait_online('run')
    if not loop:
        await round_for(accs, utc_day(), cfg, spread, threads, force='force' in args)
        log('run', 'круг закончен, бот остановлен — запусти снова завтра (после 00:00 UTC)')
        return
    while True:
        day = utc_day()
        await round_for(accounts.load() if not picked else accs, day, settings(), spread, threads)
        # sleep until the next reset (+ a few minutes), then play the new day
        nxt = (day + 1) * 86400 + cfg.get('start_after_reset_minutes', 5) * 60
        wait = max(60, nxt - time.time())
        log('run', f'следующий день через {int(wait // 3600)} ч {int(wait % 3600 // 60)} мин '
                   f'({dt.datetime.fromtimestamp(nxt).strftime("%d.%m %H:%M")} по местному)')
        while time.time() < nxt:
            await asyncio.sleep(min(300, max(1, nxt - time.time())))


if __name__ == '__main__':
    from lib import update
    update.restart_if_updated(settings().get('auto_update', True))
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log('run', 'остановлено')
