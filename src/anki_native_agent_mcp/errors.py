class UserError(Exception):
    """A problem with the caller's request (unknown deck, bad field, invalid search)."""


class SyncRefused(Exception):
    """AnkiWeb asked for a full sync that our policy will not perform."""


class SyncUnavailable(Exception):
    """AnkiWeb could not be reached or rejected the sync key."""
