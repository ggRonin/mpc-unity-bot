"""Per-account browser fingerprint, drawn from the wallet address (port of breathofestova/client/fingerprint.js).

Every account gets the same device on every launch: Chrome or Edge, Windows version, CPU cores, memory,
screen, GPU (WebGL strings) and canvas noise. The engine version is the real one of the installed Chrome
(a newer UA than the engine is easy to spot).
"""
import hashlib
import json
import struct

EDGE_SHARE = 0.15
SCREENS = [  # (width, height, devicePixelRatio), weight
    ((1920, 1080, 1), 40), ((2560, 1440, 1), 14), ((1920, 1200, 1), 6), ((1680, 1050, 1), 4),
    ((1600, 900, 1), 5), ((1536, 864, 1.25), 20), ((2560, 1600, 1.5), 4), ((3840, 2160, 1.5), 7),
]
GPUS = [  # (UNMASKED_VENDOR_WEBGL, UNMASKED_RENDERER_WEBGL), weight
    (('Google Inc. (NVIDIA)', 'ANGLE (NVIDIA, NVIDIA GeForce GTX 1060 6GB (0x00001C03) Direct3D11 vs_5_0 ps_5_0, D3D11)'), 8),
    (('Google Inc. (NVIDIA)', 'ANGLE (NVIDIA, NVIDIA GeForce GTX 1650 (0x00001F82) Direct3D11 vs_5_0 ps_5_0, D3D11)'), 12),
    (('Google Inc. (NVIDIA)', 'ANGLE (NVIDIA, NVIDIA GeForce RTX 2060 (0x00001F08) Direct3D11 vs_5_0 ps_5_0, D3D11)'), 8),
    (('Google Inc. (NVIDIA)', 'ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 (0x00002503) Direct3D11 vs_5_0 ps_5_0, D3D11)'), 16),
    (('Google Inc. (NVIDIA)', 'ANGLE (NVIDIA, NVIDIA GeForce RTX 3070 (0x00002484) Direct3D11 vs_5_0 ps_5_0, D3D11)'), 7),
    (('Google Inc. (NVIDIA)', 'ANGLE (NVIDIA, NVIDIA GeForce RTX 4060 (0x00002882) Direct3D11 vs_5_0 ps_5_0, D3D11)'), 10),
    (('Google Inc. (AMD)', 'ANGLE (AMD, Radeon RX 580 Series (0x000067DF) Direct3D11 vs_5_0 ps_5_0, D3D11)'), 7),
    (('Google Inc. (AMD)', 'ANGLE (AMD, AMD Radeon RX 6600 (0x000073FF) Direct3D11 vs_5_0 ps_5_0, D3D11)'), 6),
    (('Google Inc. (AMD)', 'ANGLE (AMD, AMD Radeon(TM) Graphics (0x00001638) Direct3D11 vs_5_0 ps_5_0, D3D11)'), 6),
    (('Google Inc. (Intel)', 'ANGLE (Intel, Intel(R) UHD Graphics 630 (0x00003E92) Direct3D11 vs_5_0 ps_5_0, D3D11)'), 8),
    (('Google Inc. (Intel)', 'ANGLE (Intel, Intel(R) Iris(R) Xe Graphics (0x00009A49) Direct3D11 vs_5_0 ps_5_0, D3D11)'), 12),
]
CORES = [(4, 10), (6, 14), (8, 30), (12, 22), (16, 18), (20, 6)]
WIN_VERSIONS = [('19.0.0', 55), ('15.0.0', 15), ('10.0.0', 30)]  # Win11 24H2 / 23H2 / Win10
# window sizes a desktop browser plausibly has on each screen (the page sees the window, not the monitor)
WINDOW_MARGIN = (0, 0)


def rng(key, salt):
    ctr = [0]

    def r():
        h = hashlib.sha256(f'{salt}:{str(key).lower()}:{ctr[0]}'.encode()).digest()
        ctr[0] += 1
        return struct.unpack('>I', h[:4])[0] / 2 ** 32
    return r


def pick(r, items):
    total = sum(w for _, w in items)
    x = r() * total
    for v, w in items:
        x -= w
        if x < 0:
            return v
    return items[-1][0]


GREASE_CHARS = ' (:-./);=?_'
GREASE_VERSIONS = ['8', '99', '24']
GREASE_ORDERS = [[0, 1, 2], [0, 2, 1], [1, 0, 2], [1, 2, 0], [2, 0, 1], [2, 1, 0]]


def brands(brand, major, full, brand_full=None):
    brand_full = brand_full or full
    grease = f'Not{GREASE_CHARS[major % 11]}A{GREASE_CHARS[(major + 1) % 11]}Brand'
    items = [(grease, GREASE_VERSIONS[major % 3], f'{GREASE_VERSIONS[major % 3]}.0.0.0'),
             ('Chromium', str(major), full), (brand, str(major), brand_full)]
    slots = [None] * 3
    for i, pos in enumerate(GREASE_ORDERS[major % 6]):
        slots[pos] = items[i]
    return ([{'brand': b, 'version': v} for b, v, _ in slots],
            [{'brand': b, 'version': f} for b, _, f in slots])


def profile(key, chrome_version):
    """The device of one account. chrome_version: the full version of the browser that will run it."""
    r = rng(key, 'gmpc-device')
    edge = r() < EDGE_SHARE
    full = chrome_version
    major = int(full.split('.')[0])
    sw, sh, dpr = pick(r, SCREENS)
    gl_vendor, gl_renderer = pick(r, GPUS)
    cores = pick(r, CORES)
    memory = pick(r, [(8, 60), (16, 40)]) if cores <= 6 else pick(r, [(8, 25), (16, 50), (32, 25)])
    ua = (f'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
          f'Chrome/{major}.0.0.0 Safari/537.36')
    if edge:
        ua += f' Edg/{major}.0.0.0'
    edge_full = f'{major}.0.{4370 + (major - 158) * 58}.{30 + int(r() * 90)}'
    b, fvl = brands('Microsoft Edge' if edge else 'Google Chrome', major, full, edge_full if edge else full)
    platform_version = pick(r, WIN_VERSIONS)
    # browser window: a bit smaller than the screen (taskbar, window frame)
    vw = sw / dpr
    vh = sh / dpr
    win_w = int(min(vw, max(1200, vw - int(r() * 120))))
    win_h = int(vh - 48 - 85 - int(r() * 40))   # taskbar + browser chrome
    return {
        'key': str(key).lower(),
        'browser': 'Edge' if edge else 'Chrome',
        'major': major,
        'userAgent': ua,
        'uaMetadata': {
            'brands': b, 'fullVersionList': fvl, 'fullVersion': edge_full if edge else full,
            'platform': 'Windows', 'platformVersion': platform_version, 'architecture': 'x86', 'model': '',
            'mobile': False, 'bitness': '64', 'wow64': False,
        },
        'cores': cores,
        'memory': memory,
        'screen': {'width': int(vw), 'height': int(vh), 'availWidth': int(vw), 'availHeight': int(vh) - 48,
                   'dpr': dpr},
        'viewport': {'width': win_w, 'height': win_h},
        'webgl': {'vendor': gl_vendor, 'renderer': gl_renderer},
        'canvasSeed': int(r() * 2 ** 31),
    }


def sec_ch_ua(p):
    return ', '.join(f'"{x["brand"]}";v="{x["version"]}"' for x in p['uaMetadata']['brands'])


def http_headers(p):
    """Headers a request from this device carries (for plain HTTP clients)."""
    return {
        'user-agent': p['userAgent'],
        'sec-ch-ua': sec_ch_ua(p),
        'sec-ch-ua-mobile': '?0',
        'sec-ch-ua-platform': '"Windows"',
    }


def page_script(p):
    """Runs in every frame before the page's own scripts: memory, WebGL strings, canvas noise.
    Replaced functions keep a native-looking toString."""
    cfg = json.dumps({'memory': p['memory'], 'webgl': p['webgl'], 'seed': p['canvasSeed']})
    return '''(() => {
  const P = %s;
  const nativeSrc = new WeakMap();
  const origToString = Function.prototype.toString;
  const fakeToString = function toString() {
    if (nativeSrc.has(this)) return nativeSrc.get(this);
    return origToString.call(this);
  };
  nativeSrc.set(fakeToString, 'function toString() { [native code] }');
  Object.defineProperty(Function.prototype, 'toString', { value: fakeToString, writable: true, configurable: true, enumerable: false });
  const wrap = (obj, name, make, kind = 'value') => {
    const d = Object.getOwnPropertyDescriptor(obj, name);
    if (!d) return;
    const orig = kind === 'get' ? d.get : d.value;
    if (typeof orig !== 'function') return;
    const fn = make(orig);
    nativeSrc.set(fn, kind === 'get' ? 'function get ' + name + '() { [native code] }' : 'function ' + name + '() { [native code] }');
    Object.defineProperty(fn, 'name', { value: kind === 'get' ? 'get ' + name : name });
    Object.defineProperty(fn, 'length', { value: orig.length });
    Object.defineProperty(obj, name, { ...d, [kind]: fn });
  };
  if (self.Navigator && 'deviceMemory' in Navigator.prototype) wrap(Navigator.prototype, 'deviceMemory', () => ({ get deviceMemory() { return P.memory; } }).__lookupGetter__('deviceMemory'), 'get');
  for (const C of [self.WebGLRenderingContext, self.WebGL2RenderingContext]) {
    if (!C) continue;
    wrap(C.prototype, 'getParameter', (orig) => ({ getParameter(p) {
      if (p === 0x9245) return P.webgl.vendor;
      if (p === 0x9246) return P.webgl.renderer;
      return orig.apply(this, arguments);
    } }).getParameter);
  }
  if (!self.CanvasRenderingContext2D) return;
  const noise = (data, w, h) => {
    let s = P.seed >>> 0;
    const n = Math.max(1, Math.floor((w * h) / 500));
    for (let i = 0; i < n; i++) {
      s = (Math.imul(s, 1103515245) + 12345) >>> 0;
      const px = (s %% (w * h)) * 4, ch = (s >>> 16) %% 3;
      if (data[px + 3]) data[px + ch] ^= 1;
    }
  };
  const origGetImageData = Object.getOwnPropertyDescriptor(CanvasRenderingContext2D.prototype, 'getImageData').value;
  const kinds = new WeakMap();
  wrap(CanvasRenderingContext2D.prototype, 'getImageData', (orig) => ({ getImageData() {
    const img = orig.apply(this, arguments);
    try { noise(img.data, img.width, img.height); } catch (e) {}
    return img;
  } }).getImageData);
  const withNoise = (orig) => function () {
    const kind = kinds.get(this);
    if (kind !== '2d' || !this.width || !this.height) return orig.apply(this, arguments);
    const copy = document.createElement('canvas');
    copy.width = this.width; copy.height = this.height;
    const c = copy.getContext('2d');
    c.drawImage(this, 0, 0);
    const img = origGetImageData.call(c, 0, 0, copy.width, copy.height);
    noise(img.data, img.width, img.height);
    c.putImageData(img, 0, 0);
    return orig.apply(copy, arguments);
  };
  wrap(HTMLCanvasElement.prototype, 'getContext', (orig) => ({ getContext(type) {
    const ctx = orig.apply(this, arguments);
    if (ctx && !kinds.has(this)) kinds.set(this, String(type) === '2d' ? '2d' : 'other');
    return ctx;
  } }).getContext);
  wrap(HTMLCanvasElement.prototype, 'toDataURL', (orig) => ({ toDataURL() { return withNoise(orig).apply(this, arguments); } }).toDataURL);
  wrap(HTMLCanvasElement.prototype, 'toBlob', (orig) => ({ toBlob() { return withNoise(orig).apply(this, arguments); } }).toBlob);
})();''' % cfg


def describe(p):
    s = p['screen']
    return (f"{p['browser']} {p['major']}, Windows {p['uaMetadata']['platformVersion']}, {p['cores']} cores, "
            f"{p['memory']} GB, screen {s['width']}x{s['height']}@{s['dpr']}, {p['webgl']['renderer'][7:40]}…")
