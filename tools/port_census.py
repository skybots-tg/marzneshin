#!/usr/bin/env python3
"""Перепись подключений по портам xray на ноде (входной или выходной).

Считаем не байты, а КТО дотянулся: раз в минуту снимаем established-сокеты,
группируем по локальному порту и храним хэши адресов-источников. Хэш, а не
адрес: для вывода «на 443 пришли те, кого нет на высоких портах» достаточно
множеств, а хранить чужие IP на ноде незачем.

Пишет одну JSON-строку на срез в /var/log/port_census.jsonl. Порт — это
конкретный хост подписки, подсеть /24 — оператор и регион клиента, число
срезов — сколько минут соединение держалось. Из этого vpn_project собирает
«у какого оператора в каком регионе какой сервер работает» — для меток в
приложении и для ИИ-поддержки.

Считаются только живые соединения: клиент присылал по ним данные за последние
``STALE_RCV_SEC`` секунд. 16.12.2026 на FAST 1 FR ~50 сокетов из сотовых сетей
РФ висели в established от 4 до 36 суток: клиент прислал ~1,8 КБ рукопожатия, а
дальше ТСПУ резал поток, и сервер так и не узнал, что соединения нет. Перепись
считала их «держит подключение 24 часа в сутки», и ИИ-поддержка советовала
этот сервер абонентам МТС, у которых он не работает. Отброшенные пишутся
отдельным числом ``stale`` — чтобы видеть, сколько их, а не гадать.

Повисшим сокет считается, только если от клиента не было ни данных, ни ACK
(``lastrcv`` и ``lastack``): клиент, который только скачивает, данных не шлёт,
но подтверждает каждый пакет. Тот же признак у сборщика ``reality_reaper.py``,
который с 16.12.2026 закрывает такие сокеты, — ``stale`` показывает, что он
ещё не успел убрать.

Ставится на весь парк `port_census_install.py`: systemd-служба и logrotate
(сутки, три поколения; вчерашний файл остаётся несжатым, его дочитывает сбор).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from collections import defaultdict

OUT = "/var/log/port_census.jsonl"
SALT = "port-census-2026-09"
INTERVAL = 60
# 0 — без срока: так её запускает служба. Срок был нужен, пока перепись
# жила разовым опытом в nohup и сама должна была остановиться.
DURATION = int(os.environ.get("CENSUS_DURATION", 0))
# Сколько клиент может молчать, оставаясь в переписи. Живой телефон с VPN шлёт
# что-нибудь (пинги мессенджеров, фоновые запросы) куда чаще; повисший сокет
# молчит сутками.
STALE_RCV_SEC = int(os.environ.get("CENSUS_STALE_RCV_SEC", 600))
_LASTRCV = re.compile(r"\blastrcv:(\d+)")
_LASTACK = re.compile(r"\blastack:(\d+)")

# С фильтром state колонка State не печатается: Recv-Q Send-Q Local Peer.
def _split_addr(token: str) -> tuple[str, int] | None:
    host, sep, port = token.rpartition(":")
    if not sep or not port.isdigit():
        return None
    return host.strip("[]"), int(port)


def listening_ports() -> set[int]:
    """Порты, которые слушает именно xray.

    Раньше брали все слушающие: тогда в перепись попадали служебные порты
    агента ноды, и в метках появлялись «серверы», которых у клиента нет.
    """
    out = subprocess.run(
        ["ss", "-lntp"], capture_output=True, text=True, timeout=30,
    ).stdout
    ports = set()
    for line in out.splitlines()[1:]:
        if "xray" not in line:
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        addr = _split_addr(parts[3])
        if not addr or addr[1] == 22:
            continue
        # API xray слушает на loopback — это не вход для клиентов
        if addr[0].startswith("127.") or addr[0] in ("::1", "localhost"):
            continue
        ports.add(addr[1])
    return ports


def parse_established(text: str) -> list[tuple[str, str, int | None, int | None]]:
    """Строки ``ss -tni state established`` → (локальный, удалённый, lastrcv, lastack), мс.

    С ``-i`` у каждого сокета вторая строка с отступом: в ней ``lastrcv`` —
    сколько миллисекунд назад клиент последний раз прислал данные, ``lastack`` —
    любой сегмент с подтверждением. Нет поля (старый ss или ноль, который ss не
    печатает) — None, такой сокет считается живым, как раньше.
    """
    out: list[tuple[str, str, int | None, int | None]] = []
    for line in text.splitlines()[1:]:
        if not line.strip():
            continue
        if line[0].isspace():
            if out and out[-1][2] is None and out[-1][3] is None:
                rcv = _LASTRCV.search(line)
                ack = _LASTACK.search(line)
                local, peer, _, _ = out[-1]
                out[-1] = (local, peer, int(rcv.group(1)) if rcv else None,
                           int(ack.group(1)) if ack else None)
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        out.append((parts[2], parts[3], None, None))
    return out


def snapshot(inbound_ports: set[int]) -> tuple[dict[int, set[str]], dict[int, int]]:
    """Живые источники по порту и число отброшенных повисших сокетов."""
    out = subprocess.run(
        ["ss", "-tni", "state", "established"],
        capture_output=True, text=True, timeout=30,
    ).stdout
    return group_live(parse_established(out), inbound_ports)


def group_live(
    sockets: list[tuple[str, str, int | None, int | None]],
    inbound_ports: set[int],
    stale_ms: int | None = None,
) -> tuple[dict[int, set[str]], dict[int, int]]:
    stale_ms = STALE_RCV_SEC * 1000 if stale_ms is None else stale_ms
    by_port: dict[int, set[str]] = defaultdict(set)
    stale: dict[int, int] = defaultdict(int)
    for local_s, peer_s, lastrcv, lastack in sockets:
        local = _split_addr(local_s)
        peer = _split_addr(peer_s)
        if not local or not peer or local[1] not in inbound_ports:
            continue
        if lastrcv is not None and lastrcv > stale_ms and lastack is not None and lastack > stale_ms:
            stale[local[1]] += 1
            continue
        by_port[local[1]].add(peer[0])
    return by_port, stale


def digest(addr: str) -> str:
    return hashlib.sha256((SALT + addr).encode()).hexdigest()[:16]


def net24(addr: str) -> str:
    """Подсеть /24 вместо адреса: оператора по ней видно, человека — нет."""
    parts = addr.split(".")
    if len(parts) == 4:
        return ".".join(parts[:3]) + ".0/24"
    return addr.rsplit(":", 1)[0] + "::/64"


def main() -> None:
    deadline = time.time() + DURATION if DURATION else None
    while deadline is None or time.time() < deadline:
        started = time.time()
        try:
            by_port, stale = snapshot(listening_ports())
            row = {
                "ts": int(started),
                "ports": {
                    str(p): {
                        "conns": len(peers),
                        "peers": sorted(digest(a) for a in peers),
                        "nets": sorted({net24(a) for a in peers}),
                    }
                    for p, peers in sorted(by_port.items())
                },
            }
            if stale:
                row["stale"] = {str(p): n for p, n in sorted(stale.items())}
            with open(OUT, "a") as f:
                f.write(json.dumps(row) + "\n")
        except Exception as e:  # перепись не должна падать из-за одного среза
            with open(OUT, "a") as f:
                f.write(json.dumps({"ts": int(started), "error": repr(e)[:200]}) + "\n")
        time.sleep(max(1, INTERVAL - (time.time() - started)))


if __name__ == "__main__":
    main()
