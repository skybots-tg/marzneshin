"""Проверять, что нода везёт тех юзеров, которых панель ей отправляла.

До сих пор проверки не было вовсе. Панель толкает изменения по одному и
считает дело сделанным; единственная полная сверка — ``RepopulateUsers`` при
переподключении. Значит, потерянная посылка живёт до следующего обрыва связи,
а если нода стоит месяцами без обрывов — месяцами. Ровно так и случилось с
правкой сервиса: обновления пачкой уходили в очередь глубиной в один слот и
молча пропадали, а узнали мы об этом от человека, который заплатил и не
получил доступ.

Сверка дешёвая: нода отдаёт отпечаток своего набора юзеров (``GetUsersDigest``),
панель считает такой же по своей БД. Совпало — дальше. Не совпало дважды
подряд — значит это не гонка с обновлением, которое ещё летит, и ноде
отправляется полная выгрузка.

Почему два раза. Между запросом отпечатка и выборкой из БД проходит время, и
любое обновление, пойманное на лету, честно даёт расхождение. Один тик — это
подозрение, два подряд — состояние.

Отпечатков два. Первый — набор юзеров и их инбаундов — смену ключа не видит, и
перевыпущенная ссылка, не доехавшая до ноды, жила там вечно: нода пускала по
старому ключу и сверку проходила. Второй учитывает и ключ. Ноды на старом
образе его не отдают (поле приходит пустым) — их сверяем по первому, иначе
каждая такая нода получала бы полную выгрузку каждые десять минут, так и не
сойдясь.
"""

import asyncio
import logging
import time

from app.db import GetDB, crud
from app.marznode.registry import node_registry
from app.marznode.users_digest import digest_of_node_users

logger = logging.getLogger(__name__)

# Сколько тиков подряд расхождение должно продержаться, прежде чем чинить.
CONFIRMATIONS = 2
# Разовое расхождение (нода перезагрузилась и поднялась пустой) сверка чинит
# сама, и человеку с ним делать нечего. Письма стоит только повторение: столько
# починок одной ноды за окно, и не чаще раза в окно.
REPEATS = 3
REPEAT_WINDOW = 24 * 3600
# Через сколько переспросить ноду, ответившую UNIMPLEMENTED. Без этого сверку
# после обновления ноды пришлось бы включать рестартом панели — и кто-нибудь
# однажды потратит на это вечер, не догадавшись, почему нода молчит.
UNSUPPORTED_RETRY = 3600

# node_id -> сколько тиков подряд отпечатки расходятся
_streak: dict[int, int] = {}
# node_id -> когда её чинили (или пытались) за последнее окно
_repairs: dict[int, list[float]] = {}
# node_id -> когда последний раз о нём писали
_last_alert: dict[int, float] = {}
# Ноды со старым marznode -> когда их об этом спросили в последний раз.
_unsupported: dict[int, float] = {}
# Ноды, с которыми сверка уже разговаривала: чтобы про включение сказать один
# раз, а не каждые пять минут. Во время раскатки нового marznode по парку это
# единственный сигнал, что нода доехала.
_seen: set[int] = set()


def _expected(node_id: int) -> tuple[int, str, str]:
    with GetDB() as db:
        return digest_of_node_users(crud.get_node_users(db, node_id))


async def check_node_drift() -> None:
    now = time.time()
    for node_id, node in node_registry.items():
        asked = _unsupported.get(node_id)
        if asked is not None and now - asked < UNSUPPORTED_RETRY:
            continue
        if not getattr(node, "synced", False):
            continue
        try:
            await _check_one(node_id, node)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("node %d: drift check failed", node_id)


async def _check_one(node_id: int, node) -> None:
    try:
        node_count, node_digest, node_keyed = await node.get_users_digest()
    except NotImplementedError:
        first_time = node_id not in _unsupported
        _unsupported[node_id] = time.time()
        log = logger.info if first_time else logger.debug
        log(
            "node %d: старый marznode без GetUsersDigest, сверка пропускается",
            node_id,
        )
        return
    except Exception as exc:  # noqa: BLE001
        # Недоступная нода — не наша тревога, о ней говорит монитор канала.
        logger.debug("node %d: digest unavailable (%s)", node_id, exc)
        _streak.pop(node_id, None)
        return

    _unsupported.pop(node_id, None)
    if node_id not in _seen:
        _seen.add(node_id)
        logger.info("node %d: сверка набора юзеров включилась", node_id)

    want_count, want_digest, want_keyed = await asyncio.to_thread(
        _expected, node_id
    )

    if node_keyed:
        agrees = node_keyed == want_keyed
    else:
        agrees = node_digest == want_digest
    if agrees:
        if _streak.pop(node_id, None):
            logger.info("node %d: расхождение не подтвердилось", node_id)
        return

    streak = _streak.get(node_id, 0) + 1
    _streak[node_id] = streak
    # Набор совпал, а с ключами нет — значит, на ноде старые ключи.
    keys_only = node_digest == want_digest
    logger.warning(
        "node %d: %s (на ноде %d, ожидается %d), подтверждение %d из %d",
        node_id,
        "ключи юзеров разошлись" if keys_only else "набор юзеров разошёлся",
        node_count,
        want_count,
        streak,
        CONFIRMATIONS,
    )
    if streak < CONFIRMATIONS:
        return

    _streak.pop(node_id, None)
    try:
        await node.resync_users()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("node %d: сверка не удалась: %s", node_id, exc)
        await _notify(
            node_id, node_count, want_count, repaired=False, keys_only=keys_only
        )
        return
    await _notify(
        node_id, node_count, want_count, repaired=True, keys_only=keys_only
    )


async def _notify(
    node_id: int,
    node_count: int,
    want_count: int,
    repaired: bool,
    keys_only: bool = False,
) -> None:
    now = time.time()
    repairs = [t for t in _repairs.get(node_id, []) if now - t < REPEAT_WINDOW]
    repairs.append(now)
    _repairs[node_id] = repairs
    if len(repairs) < REPEATS:
        logger.info("node %d: расхождение %d за сутки, пока не пишем",
                    node_id, len(repairs))
        return
    if now - _last_alert.get(node_id, 0) < REPEAT_WINDOW:
        return
    _last_alert[node_id] = now

    from app.marznode.database import _address_cache, node_name
    from app.notification.node_alerts import build_node_lines
    from app.notification.telegram import send_message

    address = _address_cache.get(node_id, "unknown")
    tail = (
        "Отправлена полная выгрузка, набор приведён к тому, что в панели."
        if repaired
        else "Выгрузку отправить не удалось — набор на ноде остался прежним."
    )
    keys_note = (
        "<b>Разошлись ключи:</b> нода пускает по старым, перевыпущенные "
        "ссылки на ней не работают\n"
        if keys_only
        else ""
    )
    text = (
        f"⚠️ <b>#NodeDrift — нода теряет юзеров</b>\n"
        f"➖➖➖➖➖➖➖➖➖\n"
        f"{build_node_lines(node_id, address, node_name(node_id))}\n"
        f"<b>Расхождений за сутки:</b> {len(repairs)}\n"
        f"<b>На ноде:</b> {node_count}\n"
        f"<b>Ожидается:</b> {want_count}\n"
        f"{keys_note}"
        f"➖➖➖➖➖➖➖➖➖\n"
        f"{tail} Разовые расхождения сверка чинит молча, а здесь они "
        f"повторяются: marznode перезапускается или обновления теряются по пути."
    )
    try:
        await send_message(text)
    except Exception:
        logger.exception("Failed to send drift alert for node %d", node_id)
