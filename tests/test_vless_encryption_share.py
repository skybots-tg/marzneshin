"""VLESS Encryption (ML-KEM-768 + X25519) доезжает до клиента.

Плечо «хостинг IHC → нода» идёт открытым HTTP, и содержимое VLESS там видно
целиком. Ключ клиента хоста (``mlkem_public_key``) шифрует его сквозь любой
транспорт, но v2share о нём не знает: в ссылке параметра нет, а в xray-конфиг
всегда пишется ``encryption: none``. Форматы, где ключ не передать (clash,
sing-box), такой хост не получают вовсе — без ключа он у них не работает.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from uuid import UUID

import pytest

from app.utils import share
from app.utils.xhttp_share import ShareData, ShareXrayConfig, SplitHttpSettings

UUID_ = UUID("6b6f3c3e-1b4b-4a39-9f0c-3a2b1c0d9e8f")
KEY = "mlkem768x25519plus.random.0rtt.AAAA_pub.BBBB-client"


def vless(remark="ELITE WEB 2", encryption=KEY, **kwargs):
    return ShareData(
        "vless",
        remark,
        "cdn.example.ru",
        443,
        uuid=UUID_,
        transport_type="splithttp",
        path="/secret",
        host="cdn.example.ru",
        sni="cdn.example.ru",
        tls="tls",
        fingerprint="firefox",
        splithttp_settings=SplitHttpSettings(mode="packet-up"),
        vless_encryption=encryption,
        **kwargs,
    )


def link_params(data) -> dict:
    return {k: v[0] for k, v in parse_qs(urlparse(data.to_link()).query).items()}


def test_link_carries_the_client_key():
    params = link_params(vless())
    assert params["encryption"] == KEY
    assert params["type"] == "xhttp"


def test_link_without_key_stays_as_before():
    assert "encryption" not in link_params(vless(encryption=None))


def test_key_is_never_put_on_trojan():
    data = ShareData("trojan", "t", "1.2.3.4", 443, password="p",
                     transport_type="tcp", vless_encryption=KEY)
    assert "encryption" not in link_params(data)


def test_xray_json_user_gets_the_key():
    config = ShareXrayConfig()
    config.add_proxies([vless()])
    outbound = json.loads(config.render())[0]["outbounds"][0]
    user = outbound["settings"]["vnext"][0]["users"][0]
    assert user["encryption"] == KEY
    assert outbound["streamSettings"]["splithttpSettings"]["mode"] == "packet-up"


def test_xray_json_without_key_keeps_none():
    config = ShareXrayConfig()
    config.add_proxies([vless(encryption=None)])
    outbound = json.loads(config.render())[0]["outbounds"][0]
    assert outbound["settings"]["vnext"][0]["users"][0]["encryption"] == "none"


def test_xray_json_chained_hop_gets_its_own_key():
    exit_hop = vless(remark="exit", encryption=KEY)
    entry = ShareData("vless", "entry", "1.2.3.4", 443, uuid=UUID_,
                      transport_type="tcp", next=exit_hop)
    outbounds = ShareXrayConfig.create_outbounds(entry)
    by_tag = {o["tag"]: o for o in outbounds}
    assert by_tag["exit"]["settings"]["vnext"][0]["users"][0]["encryption"] == KEY
    assert by_tag["entry"]["settings"]["vnext"][0]["users"][0]["encryption"] == "none"


def host(enabled=True, key=KEY, protocol="vless", inbound=True):
    return SimpleNamespace(
        mlkem_enabled=enabled,
        mlkem_public_key=key,
        inbound=(
            SimpleNamespace(protocol=SimpleNamespace(value=protocol))
            if inbound
            else None
        ),
        host_protocol=protocol,
        remark="ELITE WEB 2",
        chain=[],
    )


@pytest.mark.parametrize("h,expected", [
    (host(), KEY),
    (host(inbound=False), KEY),
    (host(enabled=False), None),
    (host(key=None), None),
    # ключи старой сломанной генерации — не в формате xray, раздавать нельзя
    (host(key="bm90LWEtaHlicmlkLXN0cmluZw=="), None),
    (host(protocol="trojan"), None),
])
def test_host_vless_encryption(h, expected):
    assert share.host_vless_encryption(h) == expected


@pytest.mark.parametrize("support,expected", [(True, 2), (False, 1)])
def test_formats_without_key_skip_encrypted_hosts(monkeypatch, support, expected):
    monkeypatch.setattr(share, "_resolve_adblock_context",
                        lambda _s: (frozenset(), "", False))
    monkeypatch.setattr(share, "create_config",
                        lambda h, *a, **kw: h.remark)
    plain = host(enabled=False)
    plain.remark = "ELITE WEB"
    configs = share.generate_user_configs(
        [], "key", 1, {}, chaining_support=True,
        hosts=[plain, host()], vless_encryption_support=support,
    )
    assert len(configs) == expected
    assert configs[0] == "ELITE WEB"
