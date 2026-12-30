"""Tests for the development server option."""

from __future__ import annotations

import urllib.parse
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bradford_white_wave_client import BradfordWhiteAuthError, BradfordWhiteClient
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry

from custom_components.bradford_white_wave import async_setup_entry
from custom_components.bradford_white_wave.config_flow import ConfigFlow
from custom_components.bradford_white_wave.dev_client import (
    DevBradfordWhiteClient,
    _with_globals,
)

PKG = "custom_components.bradford_white_wave"
CREDENTIALS = {"email": "u@example.com", "password": "pw"}


def _response(*, text: str = "", json: object = None, headers: dict | None = None) -> MagicMock:
    resp = MagicMock(status=200, headers=headers or {}, url="https://login.example/authorize")
    resp.text = AsyncMock(return_value=text)
    resp.json = AsyncMock(return_value=json)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=resp)
    context.__aexit__ = AsyncMock(return_value=False)
    return context


async def _login_and_list(client_cls: type[BradfordWhiteClient]) -> list[tuple[str, str]]:
    """Run a full login plus one API call; return each (url, body-and-headers) requested."""
    calls: list[tuple[str, str]] = []
    state = ""

    def get(url: str, **kwargs: object) -> MagicMock:
        nonlocal state
        calls.append((url, str(kwargs)))
        if "/authorize?" in url:
            state = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["state"][0]
            return _response(text='var SETTINGS = {"csrf": "c", "transId": "StateProperties=t"};')
        return _response(headers={"Location": f"app://oauth/redirect?code=abc&state={state}"})

    def b2c_post(url: str, **kwargs: object) -> MagicMock:
        calls.append((url, str(kwargs)))
        return _response(text='{"status": "200"}')

    def token_post(url: str, **kwargs: object) -> MagicMock:
        calls.append((url, str(kwargs)))
        # JWT payload {"oid": "acct"}
        token = {"access_token": "h.eyJvaWQiOiAiYWNjdCJ9.s", "refresh_token": "rt"}
        return _response(json={**token, "expires_in": 3600})

    def request(method: str, url: str, **kwargs: object) -> MagicMock:
        calls.append((url, str(kwargs)))
        return _response(json={"appliances": []})

    b2c = MagicMock(get=get, post=b2c_post)
    b2c.__aenter__ = AsyncMock(return_value=b2c)
    b2c.__aexit__ = AsyncMock(return_value=False)

    client = client_cls(session=MagicMock(post=token_post, request=request))
    with patch.object(client.auth, "_create_b2c_session", return_value=b2c):
        await client.authenticate_with_credentials("u@example.com", "pw")
    await client.auth.refresh_tokens("rt")
    await client.list_devices()
    return calls


async def test_each_client_only_contacts_its_own_servers() -> None:
    """Every login, token, refresh and API request stays within one environment."""
    dev = await _login_and_list(DevBradfordWhiteClient)
    prod = await _login_and_list(BradfordWhiteClient)
    assert len(dev) == len(prod) == 6

    dev_login = "https://bradfordwhiteappsdev.b2clogin.com/bradfordwhiteappsdev.onmicrosoft.com/"
    assert all(url.startswith(f"{dev_login}b2c_1_poc_do_not_use/") for url, _ in dev[:5])
    assert dev[5][0] == "https://gw.devapi.bradfordwhiteapps.com/wave/getApplianceList"
    assert prod[5][0] == "https://gw.prdapi.bradfordwhiteapps.com/wave/getApplianceList"

    prod_values = ("consumer.bradfordwhiteapps", "prdapi", "7899415d", "bwconnect", "Wave_SignIn")
    dev_values = ("bradfordwhiteappsdev", "devapi", "d6a9b3bf", "forthepro", "poc_do_not_use")
    assert not [value for value in prod_values if value in str(dev)]
    assert not [value for value in dev_values if value in str(prod)]


def test_library_constant_rename_is_not_silent() -> None:
    """A constant that the library no longer has must raise, not fall back to production."""
    with pytest.raises(RuntimeError, match="GONE"):
        _with_globals(BradfordWhiteClient, "Broken", {"GONE": "x"})


def _mock_client(**kwargs: object) -> MagicMock:
    return MagicMock(
        authenticate_with_credentials=AsyncMock(),
        close=AsyncMock(),
        account_id="acct-123",
        refresh_token="rt-new",
        **kwargs,
    )


async def test_setup_with_development_selected_uses_dev_client() -> None:
    """Choosing Development selects the dev client and is stored on the entry."""
    flow = ConfigFlow()
    with (
        patch(f"{PKG}.config_flow.DevBradfordWhiteClient", return_value=_mock_client()),
        patch(f"{PKG}.config_flow.BradfordWhiteClient") as prod_cls,
    ):
        result = await flow.async_step_user({**CREDENTIALS, "server": "development"})

    prod_cls.assert_not_called()
    assert result["title"] == "Bradford White Wave Dev (u@example.com)"
    assert result["data"]["use_dev_server"] is True


@pytest.mark.parametrize("step", ["reauth", "reconfigure"])
async def test_reauth_and_reconfigure_stay_on_dev(step: str) -> None:
    """Updating credentials neither offers the server choice nor moves a dev entry to production."""
    flow = ConfigFlow()
    flow.source = getattr(config_entries, f"SOURCE_{step.upper()}")
    getattr(flow, f"_{step}_entry").data["use_dev_server"] = True
    run = flow.async_step_reauth_confirm if step == "reauth" else flow.async_step_reconfigure

    form = await run()
    assert "server" not in form["data_schema"].schema

    with (
        patch(f"{PKG}.config_flow.DevBradfordWhiteClient", return_value=_mock_client()),
        patch(f"{PKG}.config_flow.BradfordWhiteClient") as prod_cls,
    ):
        result = await run(CREDENTIALS)

    prod_cls.assert_not_called()
    assert result["data"] == {**CREDENTIALS, "refresh_token": "rt-new", "use_dev_server": True}


@pytest.mark.parametrize(
    ("data", "used", "unused"),
    [
        ({"use_dev_server": True}, "DevBradfordWhiteClient", "BradfordWhiteClient"),
        ({"use_dev_server": False}, "BradfordWhiteClient", "DevBradfordWhiteClient"),
        ({}, "BradfordWhiteClient", "DevBradfordWhiteClient"),
    ],
)
async def test_entry_setup_picks_client(data: dict, used: str, unused: str) -> None:
    """Entries use their stored server; entries from before the option use production."""
    client = _mock_client(authenticate=AsyncMock(side_effect=BradfordWhiteAuthError("stop")))
    with (
        patch(f"{PKG}.{used}", return_value=client) as used_cls,
        patch(f"{PKG}.{unused}") as unused_cls,
        pytest.raises(Exception, match="stop"),
    ):
        await async_setup_entry(MagicMock(), ConfigEntry(data=data))
    used_cls.assert_called_once()
    unused_cls.assert_not_called()
