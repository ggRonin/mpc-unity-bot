"""Self-update from GitHub before the bot starts.

A git clone: `git fetch`, and if GitHub is ahead and there are no local edits, `git pull --ff-only`.
Local edits or local commits are never overwritten: the update is skipped with a warning.
A ZIP download (no .git): the VERSION file is compared with GitHub's; if GitHub's is newer, the archive of
the main branch is downloaded and only the files that are in it are written over. User files (accounts.txt,
Proxy.txt, settings.json, state/, logs/, backups/, profiles/) are not in the repository, so they are never
touched; the bundled Vercel checkpoint fingerprint (lib/vercel/vercel_machine.json) IS refreshed by updates.

When anything changed, requirements.txt is installed again if it changed, and the caller restarts itself
on the new code (see restart_if_updated)."""
import io
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile

from .log import ROOT, log

REPO = 'ggRonin/mpc-unity-bot'
BRANCH = 'main'
RAW = f'https://raw.githubusercontent.com/{REPO}/{BRANCH}/VERSION'
ZIP = f'https://codeload.github.com/{REPO}/zip/refs/heads/{BRANCH}'
VERSION_FILE = os.path.join(ROOT, 'VERSION')
# user files the ZIP update must never overwrite (vercel_machine.json is shipped now, so it is NOT here —
# an update is allowed to refresh the bundled checkpoint fingerprint)
PROTECTED = {'accounts.txt', 'proxy.txt', 'settings.json', 'state', 'logs', 'backups', 'profiles', '.venv',
             '.git'}
ENV_FLAG = 'MPC_BOT_UPDATED'


def local_version():
    try:
        with open(VERSION_FILE, encoding='utf-8') as f:
            return f.read().strip()
    except OSError:
        return '0'


def _vtuple(v):
    out = []
    for part in str(v).strip().lstrip('v').split('.'):
        num = ''.join(ch for ch in part if ch.isdigit())
        out.append(int(num) if num else 0)
    return tuple(out)


def _http_get(url, timeout=30):
    from curl_cffi import requests
    r = requests.get(url, timeout=timeout, impersonate='chrome')
    if r.status_code != 200:
        raise RuntimeError(f'{url}: HTTP {r.status_code}')
    return r.content


def _git(*args, timeout=60):
    return subprocess.run(['git', '-C', ROOT, *args], capture_output=True, text=True, timeout=timeout)


def _req_hash():
    """requirements.txt without line-ending and blank-line differences (a ZIP and a clone differ in CRLF)."""
    try:
        with open(os.path.join(ROOT, 'requirements.txt'), encoding='utf-8') as f:
            return tuple(l.strip() for l in f if l.strip())
    except OSError:
        return ()


def _update_git():
    """Returns True when the code was updated, False when it is current, None when git can not be used."""
    if not os.path.isdir(os.path.join(ROOT, '.git')) or shutil.which('git') is None:
        return None
    r = _git('fetch', '-q', 'origin', BRANCH)
    if r.returncode != 0:
        log('update', f'git fetch не удался: {(r.stderr or r.stdout).strip()[:150]}')
        return False
    behind = _git('rev-list', '--count', f'HEAD..origin/{BRANCH}').stdout.strip()
    ahead = _git('rev-list', '--count', f'origin/{BRANCH}..HEAD').stdout.strip()
    behind, ahead = int(behind or 0), int(ahead or 0)
    if not behind:
        return False
    dirty = _git('status', '--porcelain', '--untracked-files=no').stdout.strip()
    if dirty or ahead:
        log('update', f'на GitHub есть новая версия ({behind} комм.), но здесь локальные правки — '
                      f'обновление пропущено, сделай git pull сам')
        return False
    r = _git('merge', '--ff-only', f'origin/{BRANCH}')
    if r.returncode != 0:
        log('update', f'git pull не удался: {(r.stderr or r.stdout).strip()[:150]}')
        return False
    log('update', f'обновлено с GitHub ({behind} комм.) → версия {local_version()}')
    return True


def _update_zip():
    try:
        remote = _http_get(RAW, timeout=15).decode('utf-8', 'replace').strip()
    except Exception as e:
        log('update', f'не удалось проверить версию на GitHub: {str(e)[:120]}')
        return False
    local = local_version()
    if _vtuple(remote) <= _vtuple(local):
        return False
    log('update', f'на GitHub версия {remote} (здесь {local}) — скачиваю')
    data = _http_get(ZIP, timeout=120)
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            z.extractall(tmp)
        tops = [d for d in os.listdir(tmp) if os.path.isdir(os.path.join(tmp, d))]
        if len(tops) != 1:
            raise RuntimeError('неожиданная структура архива')
        src = os.path.join(tmp, tops[0])
        n = 0
        for base, dirs, files in os.walk(src):
            rel = os.path.relpath(base, src)
            dirs[:] = [d for d in dirs if d.lower() not in PROTECTED]
            for name in files:
                if name.lower() in PROTECTED:
                    continue
                dst_dir = ROOT if rel == '.' else os.path.join(ROOT, rel)
                os.makedirs(dst_dir, exist_ok=True)
                shutil.copy2(os.path.join(base, name), os.path.join(dst_dir, name))
                n += 1
    log('update', f'обновлено до версии {remote} (файлов: {n})')
    return True


def check():
    """Brings the code up to date with GitHub. Returns True when it changed (the caller must restart)."""
    if os.environ.get(ENV_FLAG):
        return False                  # this process is the restart right after an update
    before = _req_hash()
    try:
        updated = _update_git()
        if updated is None:
            updated = _update_zip()
    except Exception as e:
        log('update', f'обновление не удалось, работаю на текущей версии: {str(e)[:150]}')
        return False
    if updated and _req_hash() != before:
        log('update', 'изменился requirements.txt — ставлю пакеты')
        subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '-r', os.path.join(ROOT, 'requirements.txt')])
    return bool(updated)


def restart_if_updated(enabled=True):
    """Call first thing at start. When the code was updated, runs the same command again on the new code
    and exits with its exit code."""
    if not enabled or '--no-update' in sys.argv:
        return
    if not check():
        return
    log('update', 'перезапуск на новой версии')
    env = dict(os.environ, **{ENV_FLAG: '1'})
    code = subprocess.call([sys.executable, *sys.argv], env=env)
    sys.exit(code)
