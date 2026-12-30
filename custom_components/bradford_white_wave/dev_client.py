"""Client for Bradford White's development servers.

bradford-white-wave-client reads its server settings from module constants, with no way to pass
others in. Changing those constants would also redirect production entries, so this builds
separate classes whose methods see the development values instead.
"""

from __future__ import annotations

import contextlib
from types import FunctionType
from typing import Any

from bradford_white_wave_client import BradfordWhiteClient, BradfordWhiteConnectError
from bradford_white_wave_client.auth import BradfordWhiteAuth

DEV_BASE_URL = "https://gw.devapi.bradfordwhiteapps.com"
ENDPOINT_GET_SENSORS = "/wave/getApplianceSensors"
DEV_CLIENT_ID = "d6a9b3bf-6b00-460b-99f1-e42ca9c0cac0"
DEV_REDIRECT_URI = "com.bradfordwhiteapps.forthepro://oauth/redirect"
DEV_TENANT_DOMAIN = "bradfordwhiteappsdev.b2clogin.com"
DEV_TENANT_NAME = "bradfordwhiteappsdev.onmicrosoft.com"
DEV_POLICY = "b2c_1_poc_do_not_use"

_DEV_POLICY_URL = f"https://{DEV_TENANT_DOMAIN}/{DEV_TENANT_NAME}/{DEV_POLICY}"


def _with_globals[T: type](base: T, name: str, overrides: dict[str, Any]) -> T:
    """Subclass base with copies of its methods that see overrides as module globals."""

    def rebind(func: FunctionType) -> FunctionType:
        # Fail loudly, or a renamed constant would silently leave us talking to production.
        if missing := overrides.keys() - func.__globals__.keys():
            raise RuntimeError(f"bradford-white-wave-client no longer defines {sorted(missing)}")
        copy = FunctionType(
            func.__code__,
            {**func.__globals__, **overrides},
            func.__name__,
            func.__defaults__,
            func.__closure__,
        )
        copy.__kwdefaults__ = func.__kwdefaults__
        return copy

    namespace: dict[str, Any] = {}
    for attr, value in vars(base).items():
        if isinstance(value, FunctionType):
            namespace[attr] = rebind(value)
        elif isinstance(value, staticmethod):
            namespace[attr] = staticmethod(rebind(value.__func__))
    return type(name, (base,), namespace)


_DevAuth = _with_globals(
    BradfordWhiteAuth,
    "DevBradfordWhiteAuth",
    {
        "AUTH_URL": f"{_DEV_POLICY_URL}/oauth2/v2.0/authorize",
        "TOKEN_URL": f"{_DEV_POLICY_URL}/oauth2/v2.0/token",
        "SELF_ASSERTED_URL": f"{_DEV_POLICY_URL}/SelfAsserted",
        "CONFIRMED_URL": f"{_DEV_POLICY_URL}/api/CombinedSigninAndSignup/confirmed",
        "CLIENT_ID": DEV_CLIENT_ID,
        "REDIRECT_URI": DEV_REDIRECT_URI,
        "TENANT_DOMAIN": DEV_TENANT_DOMAIN,
        "TENANT_NAME": DEV_TENANT_NAME,
        "POLICY": DEV_POLICY,
    },
)

_DevClient = _with_globals(
    BradfordWhiteClient,
    "_DevClient",
    {"BASE_URL": DEV_BASE_URL, "BradfordWhiteAuth": _DevAuth},
)


class DevBradfordWhiteClient(_DevClient):
    """Client for the development servers, including endpoints production doesn't have yet."""

    async def get_appliance_sensors(self, mac_address: str) -> dict[str, float]:
        """Get temperature probe readings, keyed by lowercase probe name (such as "t1").

        The server asks the heater for live values and waits up to 10 seconds for them.
        """
        data = await self._request("GET", ENDPOINT_GET_SENSORS, params={"mac_address": mac_address})
        if not isinstance(data, dict):
            raise BradfordWhiteConnectError("Unexpected response format when fetching sensors.")

        readings: dict[str, float] = {}
        for name, reading in data.items():
            # Only probes the server recognizes are wrapped with details; skip anything else.
            if isinstance(reading, dict):
                with contextlib.suppress(TypeError, ValueError):
                    readings[name.lower()] = float(reading.get("value"))
        return readings
