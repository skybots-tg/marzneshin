"""What an alarm has already told, kept in a file so a panel restart is not news."""

import json
import logging
import os

logger = logging.getLogger(__name__)

# What a full disk would not take. Without it the alarm would forget what it
# just said and repeat it on every tick.
_unsaved: dict[str, dict] = {}


def load(path: str) -> dict | None:
    """None when nothing was ever saved, which is not the same as empty."""
    if path in _unsaved:
        return _unsaved[path]
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError, OSError):
        return None
    return data if isinstance(data, dict) else None


def save(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        logger.exception("cannot save %s", path)
        _unsaved[path] = data
    else:
        _unsaved.pop(path, None)
