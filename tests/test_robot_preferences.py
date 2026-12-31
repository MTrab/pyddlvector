"""Robot preference settings over the Vector RPC protocol."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pyddlvector import RobotPreferences, fetch_robot_preferences, update_robot_preferences
from pyddlvector.exceptions import VectorProtocolError
from pyddlvector.messaging import protocol


def _jdocs(payload: dict) -> protocol.PullJdocsResponse:
    return protocol.PullJdocsResponse(
        named_jdocs=[
            protocol.NamedJdoc(
                jdoc_type=protocol.ROBOT_SETTINGS,
                doc=protocol.Jdoc(json_doc=json.dumps(payload)),
            )
        ]
    )


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {
                "locale": "en-GB",
                "clock_24_hour": False,
                "temp_is_fahrenheit": True,
                "button_wakeword": 0,
            },
            RobotPreferences("en-GB", False, True, 0),
        ),
        (
            {
                "locale": "ja-JP",
                "clock_24_hour": True,
                "temp_is_fahrenheit": False,
                "button_wakeword": 1,
            },
            RobotPreferences("ja-JP", True, False, 1),
        ),
        (
            {"locale": "", "clock_24_hour": "false", "button_wakeword": 9},
            RobotPreferences(None, None, None, None),
        ),
        ({}, RobotPreferences(None, None, None, None)),
    ],
)
async def test_read_robot_preferences(payload, expected) -> None:
    client = SimpleNamespace(
        stub=SimpleNamespace(PullJdocs=object()), rpc=AsyncMock(return_value=_jdocs(payload))
    )
    assert await fetch_robot_preferences(client, timeout=5) == expected
    client.rpc.assert_awaited_once_with(
        "PullJdocs", protocol.PullJdocsRequest(jdoc_types=[protocol.ROBOT_SETTINGS]), timeout=5
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("locale", "en-AU"),
        ("default_location", "San Francisco, California"),
        ("time_zone", "Europe/London"),
        ("clock_24_hour", True),
        ("clock_24_hour", False),
        ("temp_is_fahrenheit", True),
        ("temp_is_fahrenheit", False),
        ("button_wakeword", 0),
        ("button_wakeword", 1),
    ],
)
async def test_update_only_selected_field(field, value) -> None:
    client = SimpleNamespace(rpc=AsyncMock(return_value=protocol.UpdateSettingsResponse()))
    await update_robot_preferences(client, timeout=5, **{field: value})
    method, request = client.rpc.await_args.args
    assert method == "UpdateSettings"
    assert client.rpc.await_args.kwargs == {"timeout": 5}

    # False booleans and the zero-valued enum must remain present on the wire.
    config = protocol.UpdateSettingsRequest.FromString(request.SerializeToString()).settings
    assert [(descriptor.name, actual) for descriptor, actual in config.ListFields()] == [
        (field, value)
    ]


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"locale": ""},
        {"default_location": ""},
        {"default_location": "   "},
        {"default_location": 12},
        {"time_zone": ""},
        {"time_zone": "\t"},
        {"time_zone": 12},
        {"clock_24_hour": 0},
        {"temp_is_fahrenheit": "false"},
        {"button_wakeword": 9},
        {"button_wakeword": False},
    ],
)
async def test_invalid_preference_does_not_send_rpc(kwargs) -> None:
    client = SimpleNamespace(rpc=AsyncMock())
    with pytest.raises(VectorProtocolError):
        await update_robot_preferences(client, **kwargs)
    client.rpc.assert_not_awaited()


async def test_rejected_preference_raises() -> None:
    client = SimpleNamespace(
        rpc=AsyncMock(
            return_value=protocol.UpdateSettingsResponse(
                status=protocol.ResponseStatus(code=protocol.ResponseStatus.NOT_FOUND)
            )
        )
    )
    with pytest.raises(VectorProtocolError):
        await update_robot_preferences(client, locale="en-US")


async def test_busy_preference_retries(monkeypatch) -> None:
    monkeypatch.setattr("pyddlvector.settings._UPDATE_SETTINGS_RETRY_DELAY_SECONDS", 0)
    client = SimpleNamespace(
        rpc=AsyncMock(
            side_effect=[
                protocol.UpdateSettingsResponse(code=protocol.ERROR_UPDATE_IN_PROGRESS),
                protocol.UpdateSettingsResponse(code=protocol.SETTINGS_ACCEPTED),
            ]
        )
    )
    await update_robot_preferences(client, button_wakeword=0)
    assert client.rpc.await_count == 2


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"default_location": "San Francisco, California", "time_zone": "Europe/London"},
            RobotPreferences(None, None, None, None, "San Francisco, California", "Europe/London"),
        ),
        (
            {"default_location": " ", "time_zone": 2},
            RobotPreferences(None, None, None, None),
        ),
        (
            {"default_location": False, "time_zone": " "},
            RobotPreferences(None, None, None, None),
        ),
    ],
)
async def test_read_location_and_time_zone(payload, expected) -> None:
    client = SimpleNamespace(
        stub=SimpleNamespace(PullJdocs=object()), rpc=AsyncMock(return_value=_jdocs(payload))
    )
    assert await fetch_robot_preferences(client) == expected


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("default_location", " San Francisco, California "),
        ("time_zone", " Europe/London "),
    ],
)
async def test_location_and_timezone_trim_surrounding_whitespace(field, value) -> None:
    client = SimpleNamespace(rpc=AsyncMock(return_value=protocol.UpdateSettingsResponse()))
    await update_robot_preferences(client, **{field: value})
    settings = client.rpc.await_args.args[1].settings
    assert settings.HasField(field)
    assert getattr(settings, field) == value.strip()
    assert len(settings.ListFields()) == 1
