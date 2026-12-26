"""Core runtime primitives: bootstrap context, OS write lock, leases.

Import the bootstrap function from :mod:`lithub.core.bootstrap` (the package
keeps the submodule name unshadowed so ``from lithub.core import bootstrap``
is the module itself).
"""
from .lock import (HEARTBEAT_INTERVAL, LOCK_FILE_NAME, LeaseError,
                   LeaseMismatch, LockError, LockHeldError,
                   LockUnavailableError, WriteLease, WriteLeaseRequired,
                   acquire_write_lease, describe_holder, lock_path_for,
                   probe_lock, read_lock_info, unlock_force)

__all__ = [
    "HEARTBEAT_INTERVAL", "LOCK_FILE_NAME", "LeaseError",
    "LeaseMismatch", "LockError", "LockHeldError", "LockUnavailableError",
    "WriteLease", "WriteLeaseRequired", "acquire_write_lease",
    "describe_holder", "lock_path_for", "probe_lock", "read_lock_info",
    "unlock_force",
]
