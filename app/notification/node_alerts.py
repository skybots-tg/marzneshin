from app.config.env import TELEGRAM_ADMIN_ID
from app.utils.node_country import country_label


def build_node_lines(node_id: int, address: str, node_name: str | None) -> str:
    """The "which node is this" block every node alert opens with.

    An id and an IP name the node without saying anything about it. The country
    is what decides whether an alert is worth getting out of bed for, and it is
    already written in the node's own name — see ``app.utils.node_country``.
    """
    lines = [
        f"<b>Node ID:</b> <code>{node_id}</code>",
        f"<b>Нода:</b> {node_name}" if node_name else None,
        f"<b>Страна:</b> {country_label(node_name)}",
        f"<b>Address:</b> <code>{address}</code>",
    ]
    return "\n".join(line for line in lines if line)


def build_admin_tags() -> str:
    """Build HTML mention links for all configured admin IDs."""
    if not TELEGRAM_ADMIN_ID:
        return ""
    tags = " ".join(
        f'<a href="tg://user?id={uid}">admin</a>' for uid in TELEGRAM_ADMIN_ID
    )
    return f"\n{tags}"
