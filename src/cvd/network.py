"""Validated preferences and the route selected for one attempt. No I/O on import."""

import ctypes
import hashlib
import ipaddress
import re
import sys
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum, auto
from urllib.parse import urlsplit

KIB = 1024
MIB = 1024 * KIB
PRESETS = (0, 512 * KIB, MIB, 2 * MIB, 5 * MIB, 10 * MIB)


class DNS(StrEnum):
    SYSTEM = "system"
    AUTO = "auto"
    CLOUDFLARE = "cloudflare"
    GOOGLE = "google"


class Proxy(StrEnum):
    DIRECT = auto()
    SYSTEM = auto()
    MANUAL = auto()


def endpoint(value: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 280
        or not re.fullmatch(
            r"(?:http|socks5)://(?:\[[0-9a-fA-F:.]+\]|[A-Za-z0-9.-]+):[0-9]{1,5}", value
        )
    ):
        raise ValueError("proxy")
    url = urlsplit(value)
    host = url.hostname
    if not host or not url.port or len(host) > 253:
        raise ValueError("proxy")
    if ":" in host:
        host = f"[{ipaddress.IPv6Address(host)}]"
    elif re.fullmatch(r"[0-9.]+", host):
        host = str(ipaddress.IPv4Address(host))
    elif not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split(".")
    ):
        raise ValueError("proxy")
    return f"{url.scheme}://{host}:{url.port}"


def parse_rate(value: str) -> int:
    match = re.fullmatch(
        r"([0-9]{1,7}(?:[.,][0-9]{1,3})?) *(KiB/s|MiB/s|КиБ/\u0441|МиБ/\u0441)",
        value,
        re.IGNORECASE,
    )
    if not match:
        raise ValueError("rate")
    unit = KIB if match[2][0].lower() in ("k", "к") else MIB
    amount = Decimal(match[1].replace(",", ".")) * unit
    if not KIB <= amount <= 1024 * MIB:
        raise ValueError("rate")
    return round(amount)


@dataclass(frozen=True, slots=True)
class Network:
    mode: Proxy = Proxy.DIRECT
    address: str = field(default="", repr=False)
    rate: int = 0
    dns: DNS = DNS.SYSTEM

    def __post_init__(self) -> None:
        if (
            not isinstance(self.mode, Proxy)
            or not isinstance(self.dns, DNS)
            or type(self.rate) is not int
            or (self.rate and not KIB <= self.rate <= 1024 * MIB)
        ):
            raise ValueError("network")
        if self.mode == Proxy.MANUAL:
            object.__setattr__(self, "address", endpoint(self.address))
        elif self.address != "":
            raise ValueError("proxy")

    def resolve(self) -> "Network":
        if self.mode != Proxy.SYSTEM:
            return self
        value = windows_proxy()
        if "://" not in value:
            value = "http://" + value
        if not value.startswith("http://"):
            raise ValueError("system")
        return Network(Proxy.MANUAL, value, self.rate, self.dns)

    @property
    def use_doh(self) -> bool:
        return self.mode == Proxy.DIRECT and self.dns != DNS.SYSTEM

    @property
    def constrained(self) -> bool:
        return bool(self.address or self.rate or self.use_doh)

    @property
    def fingerprint(self) -> str:
        route = f"dns:{self.dns}" if self.use_doh else self.address
        return hashlib.sha256(route.encode()).hexdigest() if route else ""


def windows_proxy() -> str:
    """Read the explicit per-user setting. Never resolve a PAC or run WPAD."""
    if sys.platform != "win32":
        raise OSError

    class Config(ctypes.Structure):
        _fields_ = [
            ("detect", ctypes.c_int),
            ("pac", ctypes.c_void_p),
            ("proxy", ctypes.c_void_p),
            ("bypass", ctypes.c_void_p),
        ]

    config = Config()
    read = ctypes.WinDLL("winhttp").WinHttpGetIEProxyConfigForCurrentUser
    free = ctypes.WinDLL("kernel32").GlobalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    if not read(ctypes.byref(config)):
        raise OSError
    try:
        if not config.proxy or config.pac:
            raise ValueError("system")
        return ctypes.wstring_at(config.proxy)
    finally:
        for ptr in (config.pac, config.proxy, config.bypass):
            if ptr:
                free(ptr)


DIRECT = Network()
