import re
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ANKI_MCP_")

    host: str = "127.0.0.1"
    port: int = 8430
    # Bare public hostnames (cloudflared forwards the Host unchanged, no port).
    allowed_hosts: Annotated[list[str], NoDecode] = []
    cf_access_team_domain: str = ""
    cf_access_aud: str = ""
    # "*" explicitly delegates identity selection to Access.
    allowed_emails: Annotated[list[str], NoDecode] = []
    state_dir: Path
    sync_key_file: Path
    # None = AnkiWeb. Set to a self-hosted sync server URL (tests use one).
    sync_endpoint: str | None = None
    auto_sync_after_seconds: int = 300
    # Two-way media sync with AnkiWeb; the first run downloads every media file.
    sync_media: bool = True
    # Tools that are not offered at all (names, or "destructive" for every
    # tool marked destructive). Unknown names stop the server at startup.
    disabled_tools: Annotated[list[str], NoDecode] = []
    # Automatic collection backups before writes (at most every 30 min); the
    # newest this many are kept. 0 turns them off.
    auto_backup_keep: int = 10

    @field_validator("allowed_hosts", "allowed_emails", "disabled_tools", mode="before")
    @classmethod
    def _split_hosts(cls, v: object) -> object:
        if isinstance(v, str):
            return [h.strip().lower() for h in v.split(",") if h.strip()]
        return v

    @model_validator(mode="after")
    def _require_access_and_hosts(self) -> "Settings":
        if not (self.cf_access_team_domain and self.cf_access_aud):
            raise ValueError(
                "Cloudflare Access is mandatory: set both ANKI_MCP_CF_ACCESS_TEAM_DOMAIN "
                "and ANKI_MCP_CF_ACCESS_AUD."
            )
        if not self.allowed_hosts:
            raise ValueError("Set ANKI_MCP_ALLOWED_HOSTS to the public hostname(s).")
        if self.allowed_emails != ["*"] and (
            not self.allowed_emails
            or any(not re.fullmatch(r"[^@*,\s]+@[^@*,\s]+", email) for email in self.allowed_emails)
        ):
            raise ValueError("Set ANKI_MCP_ALLOWED_EMAILS to email addresses or * alone.")
        if self.sync_endpoint is not None:
            validate_endpoint(self.sync_endpoint)
        return self

    @property
    def collection_path(self) -> Path:
        return self.state_dir / "collection.anki2"


def read_sync_key(path: Path) -> str:
    try:
        key = path.read_text().strip()
    except FileNotFoundError as e:
        raise RuntimeError(f"Sync key file not found: {path}") from e
    if not key:
        raise RuntimeError(f"Sync key file is empty: {path}")
    return key


def validate_endpoint(url: str) -> str:
    """Check transport before passing a password or sync key to Anki."""
    parsed = urlsplit(url)
    host = parsed.hostname
    if (
        not host
        or parsed.username is not None
        or parsed.port == 0
        or "\\" in url
        or any(ord(c) <= 32 for c in url)
    ):
        raise ValueError("Invalid sync endpoint")
    if parsed.scheme == "https":
        return url
    if parsed.scheme == "http":
        try:
            local = ip_address(host).is_loopback
        except ValueError:
            local = host == "localhost"
        if local:
            return url
    raise ValueError("Sync requires HTTPS except on loopback")
