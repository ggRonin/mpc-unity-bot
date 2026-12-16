"""Community Pre CheckIn (pre-check-in.globalmpc.tech): one on-chain checkIn() a day on opBNB (chain 204).

Contract 0x843e…5783: canCheckIn(addr), users(addr) -> (lastCheckInDay, currentStreak, longestStreak,
totalCheckIns, totalCredits, availableCredits), checkIn(). The wallet pays the gas in opBNB BNB (fractions of a
cent). RPC calls go through the account's proxy, so the wallets do not all show up from one IP."""
import time

from curl_cffi import requests
from eth_abi import decode
from eth_utils import keccak, to_checksum_address

from .log import log

CHAIN_ID = 204
CONTRACT = '0x843e4ff9242c3e81b676434b2876fb090d4a5783'
RPCS = ['https://opbnb-mainnet-rpc.bnbchain.org', 'https://opbnb.publicnode.com', 'https://1rpc.io/opbnb']


def sel(sig):
    return keccak(text=sig)[:4].hex()


class Rpc:
    def __init__(self, proxy=None):
        px = {'http': 'http://' + proxy, 'https': 'http://' + proxy} if proxy else None
        self.s = requests.Session(impersonate='chrome', timeout=25, proxies=px)

    def call(self, method, params):
        err = None
        for url in RPCS:
            try:
                r = self.s.post(url, json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).json()
            except Exception as e:
                err = e
                continue
            if 'error' in r:
                raise RuntimeError(f'{method}: {r["error"].get("message")}')
            return r['result']
        raise RuntimeError(f'{method}: RPC недоступен ({str(err)[:80]})')


def addr_arg(a):
    return a.lower().replace('0x', '').rjust(64, '0')


def checkin(acc):
    """Returns a short result string, or None when there is nothing to do."""
    rpc = Rpc(acc.proxy)
    try:
        rpc.call('eth_chainId', [])
    except Exception:
        rpc = Rpc(None)            # the proxy does not reach the RPC: go direct
    me = acc.address
    can = rpc.call('eth_call', [{'to': CONTRACT, 'data': '0x' + sel('canCheckIn(address)') + addr_arg(me)}, 'latest'])
    if not int(can, 16):
        return None
    data = '0x' + sel('checkIn()')
    bal = int(rpc.call('eth_getBalance', [me, 'latest']), 16)
    gp = int(rpc.call('eth_gasPrice', []), 16)
    gas = int(int(rpc.call('eth_estimateGas', [{'from': me, 'to': CONTRACT, 'data': data}]), 16) * 1.3)
    fee = gas * gp
    if bal < fee * 2:
        log(acc.tag, f'чек-ин: нет газа в opBNB (баланс {bal / 1e18:.8f} BNB, нужно ~{fee / 1e18:.8f})')
        return 'нет газа'
    nonce = int(rpc.call('eth_getTransactionCount', [me, 'pending']), 16)
    tx = {'chainId': CHAIN_ID, 'nonce': nonce, 'to': to_checksum_address(CONTRACT), 'value': 0, 'data': data, 'gas': gas, 'gasPrice': gp}
    raw = acc._acct.sign_transaction(tx).raw_transaction.hex()
    h = rpc.call('eth_sendRawTransaction', [raw if raw.startswith('0x') else '0x' + raw])
    status = None
    for _ in range(30):
        time.sleep(2)
        rc = rpc.call('eth_getTransactionReceipt', [h])
        if rc:
            status = int(rc['status'], 16)
            break
    if status != 1:
        log(acc.tag, f'чек-ин: транзакция {h} {"не прошла" if status == 0 else "не подтвердилась"}')
        return 'ошибка'
    u = rpc.call('eth_call', [{'to': CONTRACT, 'data': '0x' + sel('users(address)') + addr_arg(me)}, 'latest'])
    last, streak, longest, total, credits, avail = decode(['uint256'] * 6, bytes.fromhex(u[2:]))
    log(acc.tag, f'чек-ин opBNB: серия {streak} дн., всего {total}, credits {credits} (газ {fee / 1e18:.9f} BNB)')
    return f'серия {streak}'
