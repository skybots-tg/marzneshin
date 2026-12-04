import base64
import ipaddress
import json
import random
import secrets
from collections import defaultdict
from datetime import datetime as dt, timedelta
from importlib import resources
from typing import Literal, Union, List, Type
from uuid import UUID

from jdatetime import date as jd
from v2share import (
    V2Data,
    SingBoxConfig,
    ClashConfig,
    ClashMetaConfig,
    WireGuardConfig,
)
from v2share.base import BaseConfig
from v2share.data import MuxCoolSettings as V2MuxCoolSettings
from v2share.data import MuxSettings as V2MuxSettings
from v2share.data import SingBoxMuxSettings as V2SingBoxMuxSettings
from v2share.data import XMuxSettings as V2XMuxSettings
from v2share.data import XrayNoise
from v2share.links import LinksConfig

from app.config.env import (
    XRAY_SUBSCRIPTION_TEMPLATE,
    SINGBOX_SUBSCRIPTION_TEMPLATE,
    CLASH_SUBSCRIPTION_TEMPLATE,
    SUBSCRIPTION_PAGE_TEMPLATE,
)
from app.db import GetDB
from app.db.crud import get_hosts_for_user
from app.models.proxy import (
    InboundHostSecurity,
    SplitHttpSettings,
    MuxSettings,
)
from app.models.settings import SubscriptionSettings
from app.models.user import UserResponse, UserExpireStrategy
from app.templates import render_template
from app.utils.fleet_taxonomy import flag_to_iso
from app.utils.keygen import gen_uuid, gen_password, generate_curve25519_pbk
from app.utils.system import get_public_ip, readable_size
from app.utils.xhttp_share import (
    VLESS_ENCRYPTION_PREFIX,
    ShareData,
    ShareXrayConfig,
    SplitHttpSettings as V2SplitHttpSettings,
)

SERVER_IP = get_public_ip()

ACTIVITY_EMOJIS = {
    True: "✅",
    False: "❌",
}

subscription_handlers: dict[str, Type[BaseConfig]] = {
    "links": LinksConfig,
    "xray": ShareXrayConfig,
    "clash-meta": ClashMetaConfig,
    "clash": ClashConfig,
    "sing-box": SingBoxConfig,
    "wireguard": WireGuardConfig,
}

handlers_templates = {
    LinksConfig: None,
    WireGuardConfig: None,
    ShareXrayConfig: XRAY_SUBSCRIPTION_TEMPLATE
    or resources.files("app.templates") / "xray.json",
    ClashConfig: CLASH_SUBSCRIPTION_TEMPLATE,
    ClashMetaConfig: CLASH_SUBSCRIPTION_TEMPLATE,
    SingBoxConfig: SINGBOX_SUBSCRIPTION_TEMPLATE
    or resources.files("app.templates") / "sing-box.json",
}

# Форматы, в которых есть куда положить ключ VLESS Encryption. Clash и
# sing-box его не передают: хост с шифрованием там был бы нерабочим, и его
# в такую подписку не кладём.
VLESS_ENCRYPTION_HANDLERS = (LinksConfig, ShareXrayConfig)


def host_vless_encryption(host) -> str | None:
    """Ключ клиента VLESS Encryption, если хост его раздаёт."""
    if not getattr(host, "mlkem_enabled", False):
        return None
    key = getattr(host, "mlkem_public_key", None) or ""
    protocol = (
        host.inbound.protocol.value if host.inbound else host.host_protocol
    )
    if protocol != "vless" or not key.startswith(VLESS_ENCRYPTION_PREFIX):
        return None
    return key


def generate_subscription_template(
    db_user, subscription_settings: SubscriptionSettings, hosts: list = None,
    data_limit_reached: bool = False,
    node_coefficients: dict[int, float] | None = None,
):
    # When only data_limit_reached (user is otherwise enabled/not expired),
    # don't use placeholder — show real configs with labels instead
    only_data_limit = (
        data_limit_reached
        and getattr(db_user, 'enabled', True)
        and not getattr(db_user, 'expired', False)
    )
    links = generate_subscription(
        user=db_user,
        config_format="links",
        use_placeholder=not db_user.is_active
        and not only_data_limit
        and subscription_settings.placeholder_if_disabled,
        placeholder_remark=subscription_settings.placeholder_remark,
        shuffle=subscription_settings.shuffle_configs,
        hosts=hosts,
        data_limit_reached=data_limit_reached,
        node_coefficients=node_coefficients,
    ).split()
    return render_template(
        SUBSCRIPTION_PAGE_TEMPLATE,
        {"user": UserResponse.model_validate(db_user), "links": links},
    )


# Клиенты подключаются к первой записи в подписке, и российский выход в этой
# роли — тупик: человек ставил VPN как раз чтобы из страны выйти. Порядок задаёт
# weight, но bridge-health в любой момент прячет упавшие хосты, и наверх
# всплывает тот, кто остался. Поэтому голову списка проверяем отдельно от весов.
_HOME_COUNTRY = "RU"


def _is_home_country(config) -> bool:
    return flag_to_iso(getattr(config, "remark", "") or "") == _HOME_COUNTRY


def _lead_with_foreign(configs: list) -> list:
    """Поставить в начало первый нероссийский конфиг, остальной порядок сохранив."""
    if not configs or not _is_home_country(configs[0]):
        return configs
    for index, config in enumerate(configs):
        if not _is_home_country(config):
            return [config] + configs[:index] + configs[index + 1:]
    return configs  # весь список российский — выбирать не из чего


def _promote_foreign_head(handler) -> None:
    """Ещё раз поправить голову — уже после отбраковки в ``add_proxies``.

    clash и sing-box выкидывают конфиги с транспортом, который не умеют, так
    что нероссийский лидер может до рендера и не дожить.
    """
    accepted = getattr(handler, "_configs", None)
    if isinstance(accepted, list):
        accepted[:] = _lead_with_foreign(accepted)


def _load_subscription_settings_or_none() -> SubscriptionSettings | None:
    """Best-effort load of subscription settings for runtime decisions.

    Failures (no DB row, validation errors, malformed JSON) downgrade to
    ``None`` rather than breaking subscription rendering — features that
    depend on these settings (e.g. adblock-suffix) just stay disabled.
    """
    try:
        from app.db.crud.system import get_subscription_settings_cached

        with GetDB() as db:
            raw = get_subscription_settings_cached(db)
        if raw is None:
            return None
        return SubscriptionSettings.model_validate(raw)
    except Exception:
        return None


def generate_subscription(
    user: "UserResponse",
    config_format: Literal["links", "xray", "clash-meta", "clash", "sing-box"],
    as_base64: bool = False,
    use_placeholder: bool = False,
    placeholder_remark: str = "disabled",
    shuffle: bool = False,
    hosts: list = None,
    service_ids: list[int] = None,
    data_limit_reached: bool = False,
    node_coefficients: dict[int, float] | None = None,
    subscription_settings: SubscriptionSettings | None = None,
) -> str:
    """
    Generate subscription config for user.

    Args:
        hosts: Pre-loaded hosts (for performance - avoids extra DB query)
        service_ids: Pre-loaded service IDs (used if hosts not provided)
        data_limit_reached: Whether user's data limit is reached
        node_coefficients: Mapping of node_id -> usage_coefficient
        subscription_settings: Pre-loaded settings; loaded lazily from
            the cache if not supplied. Used to drive opt-in features
            like the adblock-suffix on host remarks.
    """
    extra_data = UserResponse.model_validate(user).model_dump(
        exclude={"subscription_url", "services", "inbounds"}
    )
    format_variables = setup_format_variables(extra_data)

    if config_format not in subscription_handlers.keys():
        raise ValueError(f'Unsupported format "{config_format}"')

    subscription_handler_class = subscription_handlers[config_format]
    if template_path := handlers_templates[subscription_handler_class]:
        subscription_handler = subscription_handler_class(
            template_path=template_path
        )
    else:
        subscription_handler = subscription_handler_class()

    if use_placeholder:
        placeholder_config = V2Data(
            "vmess",
            placeholder_remark.format_map(format_variables),
            "127.0.0.1",
            80,
        )
        configs = [placeholder_config]

    else:
        if subscription_settings is None:
            subscription_settings = _load_subscription_settings_or_none()
        configs = generate_user_configs(
            user.inbounds,
            user.key,
            user.id,
            format_variables,
            chaining_support=subscription_handler.chaining_support,
            vless_encryption_support=isinstance(
                subscription_handler, VLESS_ENCRYPTION_HANDLERS
            ),
            hosts=hosts,
            service_ids=service_ids,
            data_limit_reached=data_limit_reached,
            node_coefficients=node_coefficients,
            subscription_settings=subscription_settings,
        )

    if shuffle:
        # Перемешивание — осознанный выбор администратора, гарантий порядка нет
        subscription_handler.add_proxies(configs)
        config = subscription_handler.render(sort=True, shuffle=True)
    else:
        subscription_handler.add_proxies(
            _lead_with_foreign(sorted(configs, key=lambda c: c.weight))
        )
        _promote_foreign_head(subscription_handler)
        config = subscription_handler.render(sort=False, shuffle=False)

    return (
        config if not as_base64 else base64.b64encode(config.encode()).decode()
    )


def format_time_left(seconds_left: int) -> str:
    if not seconds_left or seconds_left <= 0:
        return "∞"

    minutes, seconds = divmod(seconds_left, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    months, days = divmod(days, 30)

    result = []
    if months:
        result.append(f"{months}m")
    if days:
        result.append(f"{days}d")
    if hours and (days < 7):
        result.append(f"{hours}h")
    if minutes and not (months or days):
        result.append(f"{minutes}m")
    if seconds and not (months or days):
        result.append(f"{seconds}s")
    return " ".join(result)


def calculate_client_address(interface_address: str, user_id: int) -> str:
    try:
        interface = ipaddress.ip_interface(interface_address)
        address = interface.ip
        network = interface.network
    except ValueError:
        return ""
    user_address = network[user_id]
    if user_address == network[0]:
        user_address = network.broadcast_address - 1
    if user_address == address:
        user_address = network.broadcast_address - 2
    return user_address.compressed + "/" + str(user_address.max_prefixlen)


def setup_format_variables(extra_data: dict) -> dict:
    expire_strategy = extra_data.get("expire_strategy")
    expire_datetime = extra_data.get("expire_date")
    usage_duration = extra_data.get("usage_duration")

    if expire_strategy != UserExpireStrategy.START_ON_FIRST_USE:
        if expire_datetime is not None:
            seconds_left = (expire_datetime - dt.utcnow()).total_seconds()
            expire_date = expire_datetime.date()
            jalali_expire_date = jd.fromgregorian(
                year=expire_date.year,
                month=expire_date.month,
                day=expire_date.day,
            ).strftime("%Y-%m-%d")
            days_left = (expire_datetime - dt.utcnow()).days + 1
            time_left = format_time_left(seconds_left)
        else:
            days_left, time_left, expire_date, jalali_expire_date = "∞" * 4
    else:
        if usage_duration is not None and usage_duration >= 0:
            days_left = timedelta(seconds=usage_duration).days
            time_left = format_time_left(usage_duration)
            expire_date = "-"
            jalali_expire_date = "-"
        else:
            days_left, time_left, expire_date, jalali_expire_date = "∞" * 4

    if extra_data.get("data_limit"):
        data_limit = readable_size(extra_data["data_limit"])
        data_left = extra_data["data_limit"] - extra_data["used_traffic"]
        if data_left < 0:
            data_left = 0
        data_left = readable_size(data_left)
    else:
        data_limit, data_left = "∞" * 2

    status_emoji = ACTIVITY_EMOJIS.get(extra_data.get("is_active")) or ""

    format_variables = defaultdict(
        lambda: "<missing>",
        {
            "SERVER_IP": SERVER_IP,
            "USERNAME": extra_data.get("username", "{USERNAME}"),
            "DATA_USAGE": readable_size(extra_data.get("used_traffic")),
            "DATA_LIMIT": data_limit,
            "DATA_LEFT": data_left,
            "DAYS_LEFT": days_left,
            "EXPIRE_DATE": expire_date,
            "JALALI_EXPIRE_DATE": jalali_expire_date,
            "TIME_LEFT": time_left,
            "STATUS_EMOJI": status_emoji,
        },
    )

    return format_variables


def _resolve_adblock_context(
    subscription_settings: SubscriptionSettings | None,
) -> tuple[frozenset[int], str, bool]:
    """Return ``(adblock_node_ids, suffix_text, follows_exit)``.

    When the feature is disabled (or settings cannot be loaded), the
    returned set is empty so the caller short-circuits without ever
    appending a suffix. Settings come from the cached subscription
    settings row to avoid a per-host DB hit.
    """
    if subscription_settings is None or not getattr(
        subscription_settings, "host_remark_adblock_suffix_enabled", False
    ):
        return frozenset(), "", False

    suffix_text = (
        getattr(subscription_settings, "host_remark_adblock_suffix_text", "")
        or ""
    )
    if not suffix_text:
        return frozenset(), "", False

    from app.db.crud.system import get_adblock_node_ids_cached

    with GetDB() as db:
        node_ids = get_adblock_node_ids_cached(db)

    follows_exit = bool(getattr(
        subscription_settings, "host_remark_adblock_suffix_follows_exit", False
    ))
    return node_ids, suffix_text, follows_exit


def generate_user_configs(
    inbounds: list,
    key: str,
    user_id: int,
    format_variables: dict,
    chaining_support: bool,
    hosts: list = None,
    service_ids: list[int] = None,
    data_limit_reached: bool = False,
    node_coefficients: dict[int, float] | None = None,
    subscription_settings: SubscriptionSettings | None = None,
    vless_encryption_support: bool = True,
) -> Union[List, str]:
    """
    Generate user configs from hosts.

    Args:
        hosts: Pre-loaded hosts list (recommended for performance)
        service_ids: Pre-loaded service IDs (used if hosts not provided)
        data_limit_reached: Whether user's data limit is reached
        node_coefficients: Mapping of node_id -> usage_coefficient
        subscription_settings: Pre-loaded settings; required to apply the
            adblock-suffix feature (otherwise it is silently skipped).
        vless_encryption_support: False for formats that cannot carry the
            VLESS Encryption key — such hosts are left out there.
    """
    salt = secrets.token_hex(8)
    configs = []

    if hosts is None:
        with GetDB() as db:
            hosts = get_hosts_for_user(db, user_id, service_ids=service_ids)

    (adblock_node_ids, adblock_suffix_text,
     adblock_follows_exit) = _resolve_adblock_context(subscription_settings)

    for host in hosts:
        # Skip hosts with default "Marz" remark — они не должны попадать
        # в подписки пользователей (стандартное название хоста)
        if host.remark and "Marz" in host.remark:
            continue
        chained_hosts = [c.chained_host for c in host.chain]
        if chained_hosts and not chaining_support:
            continue
        if not vless_encryption_support and host_vless_encryption(host):
            continue
        data = create_config(
            host, key, format_variables, salt, user_id, chained_hosts,
            data_limit_reached=data_limit_reached,
            node_coefficients=node_coefficients,
            adblock_node_ids=adblock_node_ids,
            adblock_suffix_text=adblock_suffix_text,
            adblock_follows_exit=adblock_follows_exit,
        )
        configs.append(data)

    return configs


def _host_touches_adblock_node(host, adblock_node_ids: frozenset[int],
                               follows_exit: bool = False) -> bool:
    """True if a node with adblock enabled handles this host's traffic.

    The ingress node always counts. The exit node counts only when
    ``host_remark_adblock_suffix_follows_exit`` is on: a bridge's traffic does
    surface through its exit, but ``inbounds.exit_node_id`` is being backfilled
    across the fleet, and letting that backfill silently rename live
    subscription entries is not a trade worth making by default.
    """
    inbound = getattr(host, "inbound", None)
    if inbound is None:
        return False
    ingress = getattr(inbound, "node_id", None)
    if ingress is not None and ingress in adblock_node_ids:
        return True
    if not follows_exit:
        return False
    egress = getattr(inbound, "exit_node_id", None)
    return egress is not None and egress in adblock_node_ids


def create_config(
    host, key, format_variables, salt, user_id, next_hosts: list | None = None,
    data_limit_reached: bool = False,
    node_coefficients: dict[int, float] | None = None,
    adblock_node_ids: frozenset[int] | None = None,
    adblock_suffix_text: str = "",
    adblock_follows_exit: bool = False,
):
    if next_hosts is None:
        next_hosts = []

    if host.inbound:
        inbound, protocol = (
            json.loads(host.inbound.config),
            host.inbound.protocol,
        )
        network = inbound.get("network")
        auth_uuid, auth_password = UUID(gen_uuid(key)), gen_password(key)
    else:
        inbound, protocol, network = {}, host.host_protocol, host.host_network
        # Для universal/direct-хостов без inbound: если uuid/пароль явно не
        # заданы на хосте — генерируем их из ключа пользователя, иначе в
        # ссылке окажется `None@...` и подписка не будет работать.
        auth_uuid = UUID(host.uuid) if host.uuid else UUID(gen_uuid(key))
        auth_password = host.password or gen_password(key)

    format_variables.update(
        {
            "PROTOCOL": (
                host.inbound.protocol.value
                if host.inbound
                else host.host_protocol
            )
        }
    )
    format_variables.update({"TRANSPORT": network or "<missing>"})

    host_snis = host.sni.split(",") if host.sni else []
    sni_list = host_snis or inbound.get("sni", [])
    if sni_list:
        sni = random.choice(sni_list).replace("*", salt)
    else:
        sni = ""

    host_hosts = host.host.split(",") if host.host else []
    req_host_list = host_hosts or inbound.get("host", [])
    if req_host_list:
        req_host = random.choice(req_host_list).replace("*", salt)
    else:
        req_host = ""

    host_tls = (
        None
        if host.security == InboundHostSecurity.inbound_default
        else host.security.value
    )
    # Автодетект reality для хостов без inbound: если на хосте задан
    # reality_public_key и явно не выбран другой режим безопасности —
    # ссылка должна содержать security=reality вместе с pbk/sid/sni/fp.
    if (
        not host_tls
        and not inbound.get("tls")
        and host.reality_public_key
    ):
        host_tls = "reality"

    host_reality_sid = None
    if host.reality_short_ids:
        host_reality_sid = random.choice(host.reality_short_ids).replace(
            "*", salt
        )
    splithttp_settings = (
        SplitHttpSettings.model_validate(host.splithttp_settings)
        if host.splithttp_settings
        else None
    )
    mux_settings = (
        MuxSettings.model_validate(host.mux_settings)
        if host.mux_settings
        else None
    )

    # Add [кончился трафик] label for nodes with usage_coefficient > 0
    # when user's data limit is reached
    remark = host.remark.format_map(format_variables)
    if data_limit_reached and node_coefficients and host.inbound:
        coeff = node_coefficients.get(host.inbound.node_id, 1.0)
        if coeff > 0:
            remark = f"[кончился трафик] {remark}"

    # Append the adblock-suffix (e.g. " NO ADS") whenever any node
    # involved in routing this host's traffic has adblock_enabled=True.
    if (
        adblock_suffix_text
        and adblock_node_ids
        and _host_touches_adblock_node(host, adblock_node_ids,
                                       adblock_follows_exit)
        and not remark.endswith(adblock_suffix_text)
    ):
        remark = f"{remark}{adblock_suffix_text}"

    host_addresses = [
        addr.strip() for addr in (host.address or "").split(",") if addr.strip()
    ]
    if len(host_addresses) > 1:
        chosen_address = host_addresses[user_id % len(host_addresses)]
    else:
        chosen_address = host.address

    data = ShareData(
        host.inbound.protocol.value if host.inbound else host.host_protocol,
        remark,
        chosen_address.format_map(format_variables),
        host.port or inbound.get("port", 0),
        transport_type=network,
        sni=sni,
        host=req_host,
        tls=host_tls or inbound.get("tls"),
        header_type=host.header_type or inbound.get("header_type"),
        alpn=host.alpn if host.alpn != "none" else None,
        path=(
            host.path.format_map(format_variables)
            if host.path
            else inbound.get("path")
        ),
        fingerprint=host.fingerprint.value or inbound.get("fp"),
        reality_pbk=inbound.get("pbk") or host.reality_public_key,
        reality_sid=inbound.get("sid") or host_reality_sid,
        client_address=calculate_client_address(
            inbound.get("address"), user_id
        ),
        flow=host.flow or inbound.get("flow"),
        dns_servers=(host.dns_servers.split(",") if host.dns_servers else []),
        mtu=host.mtu,
        allowed_ips=(
            list(map(str.strip, host.allowed_ips.split(",")))
            if host.allowed_ips
            else None
        ),
        allow_insecure=bool(host.allowinsecure),
        uuid=auth_uuid,
        password=auth_password,
        ed25519=generate_curve25519_pbk(key),
        early_data=host.early_data,
        splithttp_settings=(
            V2SplitHttpSettings(
                mode=splithttp_settings.mode,
                no_grpc_header=splithttp_settings.no_grpc_header,
                padding_bytes=splithttp_settings.padding_bytes,
                sc_min_posts_interval_ms=(
                    splithttp_settings.sc_min_posts_interval_ms
                ),
                sc_max_each_post_bytes=splithttp_settings.sc_max_each_post_bytes,
                xmux=(
                    V2XMuxSettings(**splithttp_settings.xmux.model_dump())
                    if splithttp_settings.xmux
                    else None
                ),
            )
            if splithttp_settings
            else None
        ),
        mux_settings=(
            V2MuxSettings(
                protocol=mux_settings.protocol,
                sing_box_mux_settings=(
                    V2SingBoxMuxSettings(
                        **mux_settings.sing_box_mux_settings.model_dump()
                    )
                    if mux_settings.sing_box_mux_settings
                    else None
                ),
                mux_cool_settings=(
                    V2MuxCoolSettings(
                        **mux_settings.mux_cool_settings.model_dump()
                    )
                    if mux_settings.mux_cool_settings
                    else None
                ),
            )
            if mux_settings
            else None
        ),
        http_headers=host.http_headers,
        shadowsocks_method=host.shadowsocks_method or "chacha20-ietf-poly1305",
        shadowtls_version=host.shadowtls_version
        or inbound.get("shadowtls_version"),
        weight=host.weight,
        vless_encryption=host_vless_encryption(host),
        xray_noises=(
            [XrayNoise(**noise) for noise in host.udp_noises]
            if host.udp_noises
            else None
        ),
        next=(
            create_config(
                next_hosts[0],
                key,
                format_variables,
                salt,
                user_id,
                next_hosts[1:],
            )
            if next_hosts
            else None
        ),
    )
    if host.fragment:
        data.fragment = True
        data.fragment_packets = host.fragment["packets"]
        data.fragment_length = host.fragment["length"]
        data.fragment_interval = host.fragment["interval"]

    return data


def encode_title(text: str) -> str:
    return f"base64:{base64.b64encode(text.encode()).decode()}"
