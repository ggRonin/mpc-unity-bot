"""Internet check: when the connection is down, every worker waits here instead of burning its attempts
(and good proxies are not marked bad because the PC itself was offline)."""
import socket
import threading
import time

from .log import log

_PROBES = [('1.1.1.1', 443), ('8.8.8.8', 443), ('9.9.9.9', 443), ('208.67.222.222', 443)]
_lock = threading.Lock()
_last_ok = 0.0


def online(timeout=3.0):
    for host, port in _PROBES:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def wait_online(tag='net'):
    """Returns at once if the internet answered in the last 20 s; otherwise blocks until it is back."""
    global _last_ok
    if time.time() - _last_ok < 20:
        return
    with _lock:   # one thread probes, the others wait for its answer
        if time.time() - _last_ok < 20:
            return
        if online():
            _last_ok = time.time()
            return
        log(tag, 'интернета нет — все потоки ждут, пока он вернётся')
        down = time.time()
        delay = 5
        while not online():
            time.sleep(delay)
            delay = min(delay * 2, 60)
        _last_ok = time.time()
        log(tag, f'интернет вернулся через {int(time.time() - down)} с')


def is_network_error(exc):
    s = str(exc).lower()
    return any(x in s for x in ('timed out', 'timeout', 'connection', 'resolve', 'proxy', 'tunnel', 'reset',
                                'refused', 'unreachable', 'err_', 'net::', 'eof', 'ssl'))
