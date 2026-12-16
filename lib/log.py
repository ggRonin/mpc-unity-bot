import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(ROOT, 'logs')
os.makedirs(LOG_DIR, exist_ok=True)
_lock = threading.Lock()

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass


def log(tag, msg):
    line = f'{time.strftime("%H:%M:%S")} [{tag}] {msg}'
    with _lock:
        print(line, flush=True)
        with open(os.path.join(LOG_DIR, time.strftime('%Y-%m-%d') + '.log'), 'a', encoding='utf-8') as f:
            f.write(line + '\n')
