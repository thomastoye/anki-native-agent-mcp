import argparse
import logging
import os
import sys
import tempfile
from getpass import getpass
from pathlib import Path

from anki.collection import Collection
from anki.errors import NetworkError, SyncError


def _login(endpoint: str | None) -> int:
    print("AnkiWeb email: ", end="", file=sys.stderr, flush=True)
    email = input()
    password = getpass("AnkiWeb password: ")
    with tempfile.TemporaryDirectory() as d:
        col = Collection(str(Path(d) / "collection.anki2"))
        try:
            auth = col.sync_login(email, password, endpoint)
        except (SyncError, NetworkError) as e:
            print(f"Login failed: {e}", file=sys.stderr)
            return 1
        finally:
            col.close()
    print(auth.hkey)
    return 0


def _prepare_storage(state: Path, key: Path) -> None:
    if os.name == "posix":
        os.umask(0o077)
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path, label, mode in ((state, "State directory", "700"), (key, "Sync key", "600")):
            if path.exists() and path.stat().st_mode & 0o077:
                logging.warning(
                    "%s %s has group or other permissions. Consider chmod %s.", label, path, mode
                )


def _serve() -> int:
    import uvicorn

    from .app import build_app
    from .config import Settings, read_sync_key
    from .service import AnkiService
    from .sync import Syncer

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    settings = Settings()
    _prepare_storage(settings.state_dir, settings.sync_key_file)
    syncer = Syncer(
        settings.state_dir,
        read_sync_key(settings.sync_key_file),
        settings.sync_endpoint,
        sync_media=settings.sync_media,
        auto_backup_keep=settings.auto_backup_keep,
    )
    service = AnkiService(settings.collection_path, syncer, settings.auto_sync_after_seconds)
    service.start()
    try:
        uvicorn.run(build_app(settings, service), host=settings.host, port=settings.port)
    finally:
        service.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    from .config import validate_endpoint

    p = argparse.ArgumentParser(prog="anki-native-agent-mcp")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="run the MCP server (default)")
    login = sub.add_parser("login", help="get an AnkiWeb sync key")
    login.add_argument("--print-key", action="store_true", required=True)
    login.add_argument(
        "--endpoint", type=validate_endpoint, default=None, help="custom sync server URL"
    )
    args = p.parse_args(argv)
    if args.cmd == "login":
        return _login(args.endpoint)
    return _serve()


if __name__ == "__main__":
    sys.exit(main())
