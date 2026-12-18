"""Credit reward claims, votes: the gasless relay flows the site uses.

/reward-credit/claim {serviceId, label, mode:"relay"} -> typedData + challenge -> sign ->
/reward-credit/submit {rewardId, challenge, deadline, userSig} -> /reward-credit/status {rewardId}
serviceId/label: 'deep-core'/<day>, 'daily-word'/<day>, 'achievements'/<item id>."""
import time

from .log import log

FINAL = ('confirmed', 'included')


def claim_credit(c, service, label):
    """Returns (ok, info)."""
    acc = c.acc
    st, d = c.json('POST', '/reward-credit/claim', {'serviceId': service, 'label': str(label), 'mode': 'relay'})
    claim = d.get('claim') or {}
    if st != 200:
        err = d.get('error') or st
        if st == 409 and err in ('send_in_flight', 'confirming') and claim.get('rewardId'):
            return wait_claim(c, claim['rewardId'])
        return False, err
    if claim.get('state') in FINAL:
        return False, 'already'           # claimed before
    if claim.get('state') == 'sent':
        return wait_claim(c, claim['rewardId'])
    td, ch = d.get('typedData'), d.get('challenge')
    if not td or not ch:
        return False, f'нет данных для подписи ({claim.get("state")})'
    sig = acc.sign_typed(td)
    body = {'rewardId': claim['rewardId'], 'challenge': ch, 'deadline': str(d.get('deadline')), 'userSig': sig}
    # like the site: a busy relayer / back end gets the same signed submit again while the signature is valid
    end = min(time.time() + 90, int(d.get('deadline') or 0) - 10 if d.get('deadline') else time.time() + 90)
    delay = 1.5
    while True:
        st, r = c.json('POST', '/reward-credit/submit', body)
        err = r.get('error') if isinstance(r, dict) else None
        if st == 200 or err == 'send_in_flight':
            break
        busy = st >= 500 or err in ('relayer_busy', 'lane_busy', 'accounting-unavailable', 'relayer_unfunded')
        if not busy or time.time() + delay > end:
            return False, f'submit {st} {err or r}'
        time.sleep(delay)
        delay = min(delay * 2, 15)
    got = (r.get('claim') or {}).get('state')
    ok, info = (True, got) if got in FINAL else wait_claim(c, claim['rewardId'])
    if ok:
        c.claimed = getattr(c, 'claimed', 0) + int(claim.get('amount') or 0)    # see Mine.wait_rewards
    return ok, info


def wait_claim(c, reward_id, tries=12):
    state = None
    for _ in range(tries):
        st, d = c.json('POST', '/reward-credit/status', {'rewardId': reward_id})
        if st == 200:
            state = (d.get('claim') or {}).get('state')
            if state in FINAL:
                return True, state
            if state == 'failed':
                return False, 'failed'
        time.sleep(2.5)
    return state in ('sent',), state or 'unknown'


def vote(c, proposal, choice):
    acc = c.acc
    body = {'proposalId': str(proposal['id']), 'choiceId': choice, 'action': 'cast'}
    st, d = c.json('POST', '/api/vote/relay/prepare', body)
    if st != 200:
        return False, d.get('error') or st
    if d.get('state') == 'in_flight':
        return False, 'in_flight'
    td = d.get('typedData')
    if not td:
        return False, 'нет данных для подписи'
    sig = acc.sign_typed(td)
    st, r = c.json('POST', '/api/vote/relay/submit', {'challenge': d['challenge'], 'userSig': sig,
                                                     'proposalId': str(proposal['id']), 'choiceId': choice,
                                                     'nonce': td['message'].get('nonce'), 'action': 'cast'})
    if st != 200:
        return False, r.get('error') or st
    log(acc.tag, f'голос: «{proposal.get("title")}» → вариант {choice} ({r.get("txHash") or "ok"})')
    return True, r.get('txHash')
