"""Independent local stop switch. It cannot resume automatically.

When a primary DB fails on a write request whose consequences are unknown, pause
all new simulation calls/input. A human with local file access must recover the
store and opt in to resuming; the HTTP API cannot bypass this switch.
"""
from pathlib import Path
import os,json,threading
_lock=threading.Lock()
_failed=set()
from .database import _path,timestamp
def path():return _path().with_suffix('.paused.json')
def pause(reason):
    # Fixed non-sensitive metadata only; fsync the safety receipt.
    try:
        path().parent.mkdir(parents=True,exist_ok=True)
        with path().open('x',encoding='utf-8') as f:
            json.dump({'paused':True,'reason':reason,'at':timestamp()},f);f.flush();os.fsync(f.fileno())
    except FileExistsError:pass
    except OSError:
        with _lock:_failed.add(str(path().resolve()))
        raise
def paused():
    with _lock:
        if str(path().resolve()) in _failed:return True
    return path().exists()
