import os
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
from anki.collection import Collection


@pytest.fixture
def col(tmp_path: Path):
    (tmp_path / "col").mkdir()
    c = Collection(str(tmp_path / "col" / "collection.anki2"))
    yield c
    if c.db:
        c.close()


def mark_synced(c: Collection) -> None:
    """Make a local collection look as it does right after a sync: only then
    does schema_changed() mean "a full sync would be needed", and only changes
    made since count as unsynced. (A real sync server costs a second per test.)"""
    c.db.execute("update col set ls = scm")
    for table in ("notetypes", "decks", "deck_config", "notes", "cards"):
        c.db.execute(f"update {table} set usn = 0")
    assert not c.schema_changed()


@pytest.fixture
def synced_col(tmp_path: Path):
    c = open_col(tmp_path / "synced")
    mark_synced(c)
    yield c
    if c.db:
        c.close()


DEAD_ENDPOINT = "http://127.0.0.1:1/"  # refused at once: AnkiWeb unreachable


def add_basic(col: Collection, front: str, back: str = "b", deck: str = "Default", tags=()):
    note = col.new_note(col.models.by_name("Basic"))
    note["Front"] = front
    note["Back"] = back
    note.tags = list(tags)
    col.add_note(note, col.decks.id(deck))
    return note


@dataclass
class SyncServer:
    endpoint: str

    def login(self, user: str = "u", password: str = "p") -> str:
        with tempfile.TemporaryDirectory() as d:
            c = Collection(os.path.join(d, "collection.anki2"))
            try:
                return c.sync_login(user, password, self.endpoint).hkey
            finally:
                c.close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class _Launched:
    proc: subprocess.Popen
    port: int
    log: Path


def _launch(base: Path) -> _Launched:
    port = _free_port()
    env = dict(
        os.environ,
        SYNC_USER1="u:p",
        SYNC_USER2="v:q",
        SYNC_BASE=str(base),
        SYNC_HOST="127.0.0.1",
        SYNC_PORT=str(port),
    )
    log = base / "server.log"
    with log.open("wb") as out:
        proc = subprocess.Popen(
            [sys.executable, "-m", "anki.syncserver"],
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    return _Launched(proc, port, log)


def _stop(server: _Launched) -> None:
    server.proc.terminate()
    try:
        server.proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        server.proc.kill()
        server.proc.wait(timeout=10)


def _ready(server: _Launched) -> bool:
    """The server logs "listening" once it holds its port: with tests on
    several cores, another worker's server may have taken the port first
    (ours then exits), so a connection alone proves nothing."""
    for _ in range(300):
        if server.proc.poll() is not None:
            return False
        if b"listening" in server.log.read_bytes():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture(scope="session")
def _server_queue(tmp_path_factory):
    """Each test gets a fresh server, but the next one starts in the
    background while a test runs (a start takes about a second)."""
    queue: list[_Launched] = []
    yield lambda: _launch(tmp_path_factory.mktemp("syncserver")), queue
    for server in queue:
        _stop(server)


@pytest.fixture
def sync_server(_server_queue):
    launch, queue = _server_queue
    server = queue.pop() if queue else launch()
    queue.append(launch())
    for attempt in range(3):
        if _ready(server):
            break
        _stop(server)
        if attempt == 2:
            raise RuntimeError("anki sync server did not start")
        server = launch()
    try:
        yield SyncServer(endpoint=f"http://127.0.0.1:{server.port}/")
    finally:
        _stop(server)


def open_col(path: Path) -> Collection:
    path.mkdir(parents=True, exist_ok=True)
    return Collection(str(path / "collection.anki2"))


def full_sync(col: Collection, hkey: str, endpoint: str, upload: bool) -> None:
    """Simulate the desktop resolving a full sync by hand."""
    from anki.sync import SyncAuth

    auth = SyncAuth(hkey=hkey, endpoint=endpoint)
    col.sync_collection(auth, False)
    col.close_for_full_sync()
    col.full_upload_or_download(auth=auth, server_usn=None, upload=upload)
    col.reopen(after_full_sync=True)
