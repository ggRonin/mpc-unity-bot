"""Force a fresh Vercel checkpoint solve with EACH GPU profile in the pool and report which pass, so only
profiles the server actually accepts stay shipped.

python tools/vercel_gpu_test.py [account#]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import accounts, http  # noqa: E402
from lib.vercel import _GPUS, _BASE_MACHINE  # noqa: E402
from lib import vercel  # noqa: E402
from lib.http import Client, is_checkpoint  # noqa: E402
from lib.log import log  # noqa: E402


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    acc = [a for a in accounts.load() if a.n == n][0]
    if not http.ensure_proxy(acc):
        log('gpu', 'нет прокси'); return
    base_webgl = _BASE_MACHINE.get('webgl') or {}
    results = []
    for i, (vendor, renderer) in enumerate(_GPUS):
        gpu = renderer.split(', ', 1)[-1].rsplit(' Direct3D11', 1)[0] if ', ' in renderer else renderer
        # force this profile for every address
        vercel.gpu_webgl = (lambda v, r: (lambda key: {**base_webgl,
                            'UNMASKED_VENDOR_WEBGL': v, 'UNMASKED_RENDERER_WEBGL': r}))(vendor, renderer)
        c = Client(acc)
        c._drop_cookie('_vcrcs')          # force a fresh challenge -> fresh solve with this GPU
        try:
            r = c.req('GET', '/api/auth/session')
            ok = not is_checkpoint(r) and r.status_code < 500
            results.append((gpu, ok, r.status_code))
            log('gpu', f'{i+1}/{len(_GPUS)} {gpu}: {"OK" if ok else "FAIL"} (HTTP {r.status_code})')
        except Exception as e:
            results.append((gpu, False, str(e)[:60]))
            log('gpu', f'{i+1}/{len(_GPUS)} {gpu}: FAIL — {str(e)[:60]}')
    ok = [g for g, good, _ in results if good]
    bad = [g for g, good, _ in results if not good]
    log('gpu', f'ПРОШЛИ {len(ok)}/{len(_GPUS)}: {ok}')
    if bad:
        log('gpu', f'НЕ ПРОШЛИ: {bad}')


if __name__ == '__main__':
    main()
