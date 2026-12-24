"""Run an HTML parse of a long text in a helper process, with a time limit.

Lexbor (like every HTML5 parser tried, gumbo included) has inputs whose parse
time grows with the square of their size: deep nesting, or one tag with tens
of thousands of distinct attributes. No cheap pre-check catches them all,
because which markup counts as a tag depends on the parser's context. A text
up to SMALL characters cannot be slow and is parsed here; a longer one goes to
a helper process, which is killed when it runs past TIMEOUT. The caller then
falls back (a crude strip for reads; "unchecked" for the script check).
"""

import hashlib
import logging
import multiprocessing
import threading
from collections import OrderedDict
from collections.abc import Callable

log = logging.getLogger(__name__)

SMALL = 20_000
# Realistic markup parses at about 1M chars a second; a field is at most 500k
# chars, a rendered card a few of them.
TIMEOUT = 2.0
# Starting the helper (importing the parser) is not part of the limit.
START_TIMEOUT = 15.0
_REMEMBERED = 256

_lock = threading.Lock()
_proc = None
_conn = None
# Results by (function, text), so one text always gets the same answer (a
# before/after comparison must not depend on the machine's load) and a slow
# text does not wait again. None marks a text that ran out of time.
_results: OrderedDict[tuple[str, str], object] = OrderedDict()


def _serve(conn) -> None:
    from . import render

    conn.send("ready")
    while True:
        try:
            name, text = conn.recv()
        except (EOFError, OSError):
            return
        conn.send(getattr(render, name)(text))


def _start():
    """Start the helper and wait until it is ready; None if it cannot start."""
    global _proc, _conn
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=_serve, args=(child,), daemon=True, name="html-parse")
    try:
        proc.start()
    except OSError as e:
        log.warning("HTML parse helper did not start: %s", e)
        parent.close()
        child.close()
        return None
    child.close()
    _proc, _conn = proc, parent
    try:
        if parent.poll(START_TIMEOUT) and parent.recv() == "ready":
            return parent
    except (EOFError, OSError):
        pass
    log.warning("HTML parse helper did not get ready")
    _stop()
    return None


def _stop() -> None:
    global _proc, _conn
    if _proc is not None:
        _proc.kill()
        _proc.join(5)
    if _conn is not None:
        _conn.close()
    _proc = _conn = None


def run(fn: Callable, text: str, remember: bool = True):
    """fn(text), or None when it did not finish in time. remember=False
    keeps a result out of the cache (a slow text is remembered either way)."""
    if len(text) <= SMALL:
        return fn(text)
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
    key = (fn.__name__, digest)
    with _lock:
        # A text too slow for one parse is too slow for the others: no second wait.
        if ("slow", digest) in _results:
            return None
        if key in _results:
            _results.move_to_end(key)
            return _results[key]
        out = None
        try:
            alive = _proc is not None and _proc.is_alive()
            conn = _conn if alive else _start()
            if conn is None:
                return None  # not remembered: the next call tries again
            conn.send((fn.__name__, text))
            if conn.poll(TIMEOUT):
                out = conn.recv()
            else:
                log.warning("HTML parse of %d chars ran out of time", len(text))
                _stop()
                key = ("slow", digest)
        except (EOFError, OSError) as e:
            log.warning("HTML parse helper failed: %s", e)
            _stop()
            return None
        except BaseException:
            _stop()  # never leave a late reply in the pipe
            raise
        if out is not None and not remember:
            return out
        _results[key] = out
        while len(_results) > _REMEMBERED:
            _results.popitem(last=False)
        return out
