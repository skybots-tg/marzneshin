"""Since when the panel has, or has not, been able to talk to each node.

The database keeps the current status and stamps ``last_status_change`` on
every retry, so a node that died in October looks like one that died a minute
ago. The alarms need the other number: when this stretch began. It is noted at
the one place every status write goes through (``MarzNodeDB.set_status``) and
lives in memory -- after a panel restart a node is simply unknown until its
first connection attempt.
"""

import time
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Contact:
    up: bool
    since: float  # unix time this stretch began
    error: str | None = None  # the latest one, while down


_contacts: dict[int, Contact] = {}


def note(node_id: int, up: bool, error: str | None = None) -> None:
    current = _contacts.get(node_id)
    if current is None or current.up != up:
        _contacts[node_id] = Contact(up, time.time(), error)
    elif error and error != current.error:
        _contacts[node_id] = replace(current, error=error)


def contact(node_id: int) -> Contact | None:
    """None: not heard from since the panel started."""
    return _contacts.get(node_id)


def is_down(node_id: int) -> bool:
    current = _contacts.get(node_id)
    return current is not None and not current.up


def forget(node_id: int) -> None:
    _contacts.pop(node_id, None)
