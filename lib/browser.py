"""A real Chrome per account (Playwright): its own profile folder, proxy and fingerprint, and a wallet injected
into the page (EIP-1193 + EIP-6963) whose signatures are made here in Python with the account's key.

The site then runs its own game code (moves, hashes, relay records); the bot only presses its buttons."""
import asyncio
import hashlib
import time
import json
import os

import aiohttp
from rebrowser_playwright.async_api import async_playwright

from . import fingerprint
from .http import CHROME_VERSION_FILE, SITE, chrome_version
from .log import ROOT, log

PROFILES = os.path.join(ROOT, 'profiles')
RPCS = {
    56: ['https://bsc-dataseed.bnbchain.org', 'https://bsc-dataseed1.defibit.io', 'https://bsc-rpc.publicnode.com'],
    204: ['https://opbnb-mainnet-rpc.bnbchain.org', 'https://opbnb-rpc.publicnode.com', 'https://opbnb.drpc.org'],
}
WALLET_NAME = 'Rabby Wallet'
WALLET_RDNS = 'io.rabby'
WALLET_ICON = ('data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAz'
               'MiAzMiI+PHJlY3Qgd2lkdGg9IjMyIiBoZWlnaHQ9IjMyIiByeD0iOCIgZmlsbD0iI2Y2ODUxYiIvPjwvc3ZnPg==')

WALLET_JS = r'''(() => {
  if (window.__gmpcInjected) return; window.__gmpcInjected = true;
  const ADDR = %(addr)s, CHAINS = ['0x38', '0xcc'];
  let CHAIN = '0x38';
  const listeners = {};
  const nativeFetch = window.fetch.bind(window), BRIDGE = %(bridge)s;
  const emit = (ev, ...a) => (listeners[ev] || []).slice().forEach((f) => { try { f(...a); } catch (e) {} });
  let seq = 0;
  const provider = {
    isRabby: true, isMetaMask: true, chainId: CHAIN, networkVersion: '56',
    selectedAddress: ADDR, isConnected: () => true,
    async request({ method, params }) {
      switch (method) {
        case 'eth_chainId': return CHAIN;
        case 'net_version': return String(parseInt(CHAIN, 16));
        case 'eth_accounts': case 'eth_requestAccounts': return [ADDR];
        case 'wallet_requestPermissions': case 'wallet_getPermissions':
          return [{ parentCapability: 'eth_accounts', caveats: [{ type: 'restrictReturnedAccounts', value: [ADDR] }] }];
        case 'wallet_revokePermissions': return null;
        case 'wallet_switchEthereumChain': {
          const id = '0x' + parseInt(String(params?.[0]?.chainId || '0'), 16).toString(16);
          if (!CHAINS.includes(id)) { const err = new Error('Unrecognized chain ID ' + id); err.code = 4902; throw err; }
          if (id !== CHAIN) { CHAIN = id; provider.chainId = id; provider.networkVersion = String(parseInt(id, 16)); emit('chainChanged', id); }
          return null;
        }
        case 'wallet_addEthereumChain': {
          const id = '0x' + parseInt(String(params?.[0]?.chainId || '0'), 16).toString(16);
          if (!CHAINS.includes(id)) { const err = new Error('Chain not supported ' + id); err.code = 4902; throw err; }
          return null;
        }
        case 'wallet_getCapabilities': return {};
      }
      const id = ++seq;
      const res = await nativeFetch(BRIDGE, { method: 'POST', body: JSON.stringify({ id, method, params: params || [], chain: parseInt(CHAIN, 16) }), cache: 'no-store' });
      const r = await res.json();
      if (r.error) { const err = new Error(r.error.message); err.code = r.error.code; throw err; }
      return r.result;
    },
    on(ev, f) { (listeners[ev] = listeners[ev] || []).push(f); return provider; },
    addListener(ev, f) { return provider.on(ev, f); },
    removeListener(ev, f) { listeners[ev] = (listeners[ev] || []).filter((x) => x !== f); return provider; },
    off(ev, f) { return provider.removeListener(ev, f); },
    removeAllListeners() { for (const k in listeners) delete listeners[k]; return provider; },
    enable() { return provider.request({ method: 'eth_requestAccounts' }); },
    send(m, p) { return typeof m === 'string' ? provider.request({ method: m, params: p }) : provider.request(m); },
    sendAsync(payload, cb) { provider.request(payload).then((r) => cb(null, { id: payload.id, jsonrpc: '2.0', result: r }), (e) => cb(e)); },
  };
  Object.defineProperty(window, 'ethereum', { value: provider, writable: false, configurable: true });
  const info = Object.freeze({ uuid: %(uuid)s, name: %(name)s, icon: %(icon)s, rdns: %(rdns)s });
  const announce = () => window.dispatchEvent(new CustomEvent('eip6963:announceProvider', { detail: Object.freeze({ info, provider }) }));
  window.addEventListener('eip6963:requestProvider', announce);
  announce();
  try {
    if (!localStorage.getItem('wagmi.recentConnectorId')) localStorage.setItem('wagmi.recentConnectorId', JSON.stringify(%(rdns)s));
  } catch (e) {}
})();'''


class Browser:
    """One account's browser. Use: async with Browser(acc, headless=True) as b: page = b.page"""

    def __init__(self, acc, headless=True, on_sign=None):
        self.acc = acc
        self.headless = headless
        self.on_sign = on_sign       # callback(kind, payload) -> bool: may refuse a signature
        self.fp = fingerprint.profile(acc.address, chrome_version())
        self.pw = None
        self.ctx = None
        self.page = None
        self.signed = []             # (kind, primaryType/summary) of every signature made
        self._rpc_i = 0
        self._http = None

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *a):
        await self.close()

    async def start(self):
        self.pw = await async_playwright().start()
        cred, hp = self.acc.proxy.split('@')
        user, pw = cred.split(':', 1)
        prof = os.path.join(PROFILES, self.acc.address.lower())
        os.makedirs(prof, exist_ok=True)
        fp = self.fp
        self.ctx = await self.pw.chromium.launch_persistent_context(
            prof, channel='chrome', headless=self.headless,
            proxy={'server': 'http://' + hp, 'username': user, 'password': pw},
            user_agent=fp['userAgent'], viewport=fp['viewport'],
            screen={'width': fp['screen']['width'], 'height': fp['screen']['height']},
            device_scale_factor=fp['screen']['dpr'], locale='ru-RU',
            args=['--disable-blink-features=AutomationControlled', '--no-first-run', '--no-default-browser-check',
                  f'--window-size={fp["viewport"]["width"]},{fp["viewport"]["height"] + 85}'],
            ignore_default_args=['--enable-automation'],
        )
        # remember the real engine version: the fingerprint's UA and client hints must name it
        try:
            ver = self.ctx.browser.version if self.ctx.browser else None
        except Exception:
            ver = None
        if ver and ver != chrome_version():
            with open(CHROME_VERSION_FILE, 'w', encoding='utf-8') as f:
                f.write(ver)
        self.bridge = '/.well-known/gmpc-' + hashlib.sha256(('bridge:' + self.acc.address.lower()).encode()).hexdigest()[:16]
        await self.ctx.route('**' + self.bridge + '*', self._bridge)
        await self.ctx.add_init_script(fingerprint.page_script(fp))
        await self.ctx.add_init_script(WALLET_JS % {
            'addr': json.dumps(self.acc.address), 'uuid': json.dumps('7f1c2d4e-0b9a-4c55-9e2a-' + self.acc.address[2:14].lower()),
            'name': json.dumps(WALLET_NAME), 'bridge': json.dumps(self.bridge), 'icon': json.dumps(WALLET_ICON), 'rdns': json.dumps(WALLET_RDNS)})
        await self._wagmi_cookies()
        self.page = self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()
        self.ctx.on('page', lambda p: asyncio.ensure_future(self._apply_ua(p)))
        await self._apply_ua(self.page)
        return self

    async def _wagmi_cookies(self):
        """The site keeps wagmi's connection in cookies: say the injected wallet is connected (as after a
        first connect), so the page reconnects to it on load and can ask it for signatures."""
        uid = hashlib.sha256(('wagmi-uid:' + self.acc.address.lower()).encode()).hexdigest()[:11]
        store = {'state': {'connections': {'__type': 'Map', 'value': [[uid, {
            'accounts': [self.acc.address], 'chainId': 56,
            'connector': {'id': WALLET_RDNS, 'name': WALLET_NAME, 'type': 'injected', 'uid': uid}}]]},
            'chainId': 56, 'current': uid}, 'version': 3}
        have = {c['name'] for c in await self.ctx.cookies(SITE)}
        cookies = []
        if 'wagmi.recentConnectorId' not in have:
            cookies.append({'name': 'wagmi.recentConnectorId', 'value': json.dumps(WALLET_RDNS)})
        if 'wagmi.store' not in have:
            cookies.append({'name': 'wagmi.store', 'value': json.dumps(store, separators=(',', ':'))})
        if cookies:
            await self.ctx.add_cookies([{**c, 'domain': 'app.globalmpc.tech', 'path': '/', 'secure': True,
                                         'sameSite': 'Lax', 'expires': time.time() + 30 * 86400} for c in cookies])

    async def _apply_ua(self, page):
        try:
            cdp = await self.ctx.new_cdp_session(page)
            await cdp.send('Emulation.setUserAgentOverride', {
                'userAgent': self.fp['userAgent'], 'platform': 'Win32', 'acceptLanguage': 'ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7',
                'userAgentMetadata': self.fp['uaMetadata']})
            await cdp.send('Emulation.setHardwareConcurrencyOverride', {'hardwareConcurrency': self.fp['cores']})
        except Exception as e:
            log(self.acc.tag, f'fingerprint: {e}')

    async def close(self):
        try:
            if self._http:
                await self._http.close()
        except Exception:
            pass
        try:
            if self.ctx:
                await self.ctx.close()
        except Exception:
            pass
        try:
            if self.pw:
                await self.pw.stop()
        except Exception:
            pass

    # ---------- wallet ----------
    async def _bridge(self, route):
        try:
            body = await self._wallet_call(None, route.request.post_data or '{}')
        except Exception as e:
            body = json.dumps({'error': {'code': -32603, 'message': str(e)}})
        await route.fulfill(status=200, content_type='application/json', body=body,
                            headers={'cache-control': 'no-store'})

    async def _wallet_call(self, source, raw):
        req = json.loads(raw)
        m, params = req['method'], req.get('params') or []
        try:
            if m == 'personal_sign':
                data = params[0]
                b = bytes.fromhex(data[2:]) if isinstance(data, str) and data.startswith('0x') else str(data).encode()
                if self.on_sign and self.on_sign('message', b) is False:
                    return json.dumps({'error': {'code': 4001, 'message': 'User rejected the request.'}})
                self.signed.append(('message', b[:40]))
                return json.dumps({'result': self.acc.sign_message_bytes(b)})
            if m in ('eth_signTypedData_v4', 'eth_signTypedData_v3', 'eth_signTypedData'):
                typed = params[1] if isinstance(params[0], str) and params[0].startswith('0x') and len(params[0]) == 42 else params[0]
                if isinstance(typed, str):
                    typed = json.loads(typed)
                if self.on_sign and self.on_sign('typed', typed) is False:
                    return json.dumps({'error': {'code': 4001, 'message': 'User rejected the request.'}})
                self.signed.append(('typed', typed.get('primaryType')))
                return json.dumps({'result': self.acc.sign_typed(typed)})
            if m in ('eth_sendTransaction', 'eth_signTransaction', 'eth_sign', 'wallet_sendCalls'):
                log(self.acc.tag, f'кошелёк: отклонил {m} (бот не платит газ)')
                return json.dumps({'error': {'code': 4001, 'message': 'User rejected the request.'}})
            return json.dumps({'result': await self._rpc(m, params, int(req.get('chain') or 56))})
        except RpcError as e:
            return json.dumps({'error': {'code': e.code, 'message': str(e)}})
        except Exception as e:
            log(self.acc.tag, f'кошелёк {m}: {e}')
            return json.dumps({'error': {'code': -32603, 'message': str(e)}})

    async def _rpc(self, method, params, chain=56):
        if not self._http:
            self._http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        last = None
        rpcs = RPCS.get(chain) or RPCS[56]
        for i in range(len(rpcs)):
            url = rpcs[(self._rpc_i + i) % len(rpcs)]
            try:
                async with self._http.post(url, json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}) as r:
                    d = await r.json(content_type=None)
                if 'error' in d:
                    raise RpcError(d['error'].get('message', 'rpc error'), d['error'].get('code', -32603))
                return d.get('result')
            except RpcError:
                raise
            except Exception as e:
                last = e
                self._rpc_i += 1
        raise RuntimeError(f'rpc {method}: {last}')

    # ---------- page helpers ----------
    async def fetch(self, path, method='GET', body=None, headers=None):
        """A request from inside the page (same cookies, IP and fingerprint as the site's own)."""
        return await self.page.evaluate('''async ([path, method, body, headers]) => {
            const h = Object.assign({'content-type': 'application/json'}, headers || {});
            if (!h['x-mpc-cid']) { try { h['x-mpc-cid'] = 'web-' + (sessionStorage.getItem('mpc:cid') || crypto.randomUUID()); } catch (e) { h['x-mpc-cid'] = 'web-' + crypto.randomUUID(); } }
            const r = await fetch(path, { method, headers: h, body: body == null ? undefined : JSON.stringify(body), credentials: 'include' });
            const t = await r.text(); let j = null; try { j = JSON.parse(t); } catch (e) {}
            return { status: r.status, json: j, text: j ? null : t.slice(0, 400) };
        }''', [path, method, body, headers])


class RpcError(Exception):
    def __init__(self, msg, code):
        super().__init__(msg)
        self.code = code
