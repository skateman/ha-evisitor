"""Validate the shipped blueprints load via HA's own loader.

We use the blueprint module's own ``BLUEPRINT_SCHEMA`` rather than the
automation ``PLATFORM_SCHEMA``: the latter validates the *substituted*
form (with real values), not the template form (which still contains
``Input()`` placeholders for ``!input`` references). Catching every
issue beyond YAML well-formedness + input declaration is a job for the
hassfest tooling.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from homeassistant.components.automation.config import async_validate_config_item
from homeassistant.components.blueprint.models import Blueprint, BlueprintInputs
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.core import Context, HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.script import Script
from homeassistant.helpers.script_variables import ScriptVariables
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util import yaml as ha_yaml
from pytest_homeassistant_custom_component.common import async_fire_time_changed

BLUEPRINT_DIR = (
    Path(__file__).resolve().parents[2]
    / "custom_components"
    / "evisitor"
    / "blueprints"
    / "automation"
    / "evisitor"
)


@pytest.mark.parametrize(
    "filename,expected_inputs",
    [
        (
            "auto_check_in.yaml",
            {
                "person",
                "mode",
                "presence_debounce_minutes",
                "stay_days",
                "check_out_time",
                "platform",
                "notify_service",
                "telegram_chat_id",
                "notification_title",
                "notification_message",
                "check_in_action_label",
                "skip_action_label",
                "check_in_done_message",
                "skip_done_message",
                "notification_timeout_minutes",
            },
        ),
        (
            "auto_check_out.yaml",
            {
                "person",
                "mode",
                "grace_minutes",
                "sweep_time",
                "long_absence_hours",
                "platform",
                "notify_service",
                "telegram_chat_id",
                "notification_title",
                "notification_message",
                "check_out_action_label",
                "keep_in_action_label",
                "check_out_done_message",
                "keep_in_done_message",
                "notification_timeout_minutes",
            },
        ),
        (
            "nightly_sliding_extender.yaml",
            {
                "person",
                "schedule",
                "stay_days",
                "only_if_home",
            },
        ),
    ],
)
def test_blueprint_inputs_match_expected_set(
    filename: str, expected_inputs: set[str]
) -> None:
    path = BLUEPRINT_DIR / filename
    raw = ha_yaml.load_yaml(str(path))
    blueprint = Blueprint(
        raw,
        expected_domain="automation",
        path=str(path),
        schema=BLUEPRINT_SCHEMA,
    )
    assert set((blueprint.inputs or {}).keys()) == expected_inputs


@pytest.mark.parametrize(
    "filename,inputs",
    [
        # Regression for the bug where an empty `notify_service` default
        # (the Telegram path) trips HA's static service-name validator
        # because `service: !input notify_service` substitutes literally
        # to `service: ""` even when the companion branch is dead.
        (
            "auto_check_in.yaml",
            {
                "person": ["person.demo_user"],
                "platform": "telegram",
                "telegram_chat_id": "123456",
                "presence_debounce_minutes": 15,
                "stay_days": 2,
                "notification_timeout_minutes": 120,
            },
        ),
        (
            "auto_check_out.yaml",
            {
                "person": ["person.demo_user"],
                "platform": "telegram",
                "telegram_chat_id": "123456",
                "grace_minutes": 120,
                "sweep_time": "20:00:00",
                "long_absence_hours": 6,
                "notification_timeout_minutes": 60,
            },
        ),
    ],
)
async def test_blueprint_substitutes_and_validates_with_telegram_defaults(
    hass: HomeAssistant, filename: str, inputs: dict
) -> None:
    """Instantiate each blueprint with platform=telegram and
    ``notify_service`` left at its empty default, then run the
    substituted YAML through the automation config validator. This
    is the exact path that fails when ``service: !input notify_service``
    inlines to ``service: ""`` at parse time."""
    path = BLUEPRINT_DIR / filename
    raw = ha_yaml.load_yaml(str(path))
    blueprint = Blueprint(
        raw,
        expected_domain="automation",
        path=str(path),
        schema=BLUEPRINT_SCHEMA,
    )

    blueprint_inputs = BlueprintInputs(
        blueprint,
        {
            "use_blueprint": {
                "path": filename,
                "input": inputs,
            },
            "alias": "regression-test",
        },
    )
    blueprint_inputs.validate()
    substituted = blueprint_inputs.async_substitute()

    # If the companion branch's `service:` field still inlined to ""
    # this call raises with the user-reported "Service does not match
    # format <domain>.<name>" error.
    validated = await async_validate_config_item(hass, "regression-test", substituted)
    assert validated is not None


PERSON = "person.demo_user"


def _check_in_config(**overrides: Any) -> dict[str, Any]:
    path = BLUEPRINT_DIR / "auto_check_in.yaml"
    blueprint = Blueprint(
        ha_yaml.load_yaml(str(path)),
        expected_domain="automation",
        path=str(path),
        schema=BLUEPRINT_SCHEMA,
    )
    inputs = BlueprintInputs(
        blueprint,
        {
            "use_blueprint": {
                "path": path.name,
                "input": {
                    "person": [PERSON],
                    "platform": "telegram",
                    "telegram_chat_id": "123",
                    **overrides,
                },
            },
            "alias": "check-in test",
        },
    )
    return inputs.async_substitute()


async def test_check_in_ignores_tracker_recovery_but_debounces_confirmed_arrival(
    hass: HomeAssistant, freezer
) -> None:
    calls: list[dict[str, Any]] = []

    async def record(call: ServiceCall) -> None:
        calls.append(call.data)

    hass.services.async_register("evisitor", "check_in_person", record)
    config = _check_in_config(mode="silent", presence_debounce_minutes=15)
    assert await async_setup_component(hass, "automation", {"automation": [config]})
    await hass.async_block_till_done()

    async def advance(minutes: int) -> None:
        freezer.tick(timedelta(minutes=minutes))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()

    for previous in (None, "unknown", "unavailable"):
        if previous is not None:
            hass.states.async_set(PERSON, previous)
            await hass.async_block_till_done()
        hass.states.async_set(PERSON, "home")
        await hass.async_block_till_done()
        await advance(16)
        assert not calls

    hass.states.async_set(PERSON, "work")
    hass.states.async_set(PERSON, "home")
    arrival = hass.states.get(PERSON)
    assert arrival is not None
    await hass.async_block_till_done()
    await advance(14)
    assert not calls
    await advance(2)
    assert calls == [{"person": PERSON, "stay_from": arrival.last_changed.isoformat()}]


@pytest.fixture
async def check_in_script(hass: HomeAssistant):
    config = await async_validate_config_item(
        hass, "test", _check_in_config(notification_timeout_minutes=1)
    )
    assert config is not None
    script_vars = config["variables"]
    assert isinstance(script_vars, ScriptVariables)
    script = Script(hass, config["actions"], "test", "automation", script_mode="parallel")
    tasks = []

    async def start():
        hass.states.async_set(PERSON, "home", {"friendly_name": "Guest"})
        rendered = script_vars.async_render(
            hass, {"trigger": {"entity_id": PERSON, "to_state": hass.states.get(PERSON)}}
        )
        listeners_before = hass.bus.async_listeners().get("telegram_callback", 0)
        task = asyncio.create_task(script.async_run(rendered, context=Context()))
        tasks.append(task)
        async with asyncio.timeout(5):
            while (
                hass.bus.async_listeners().get("telegram_callback", 0)
                < listeners_before + 2
            ):
                assert not task.done(), "Script stopped before listening for callbacks"
                await asyncio.sleep(0.01)
        return task

    try:
        yield start
    finally:
        await script.async_stop()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture
def check_in_calls(hass: HomeAssistant, request):
    calls: list[ServiceCall] = []

    async def record(call: ServiceCall) -> dict[str, Any] | None:
        calls.append(call)
        if call.service == "send_message":
            return {"chats": [{"chat_id": 123, "message_id": len(calls)}]}
        if call.service == "check_in_person" and getattr(request, "param", False):
            raise HomeAssistantError("Residence city missing")
        return None

    hass.services.async_register(
        "telegram_bot", "send_message", record, supports_response=SupportsResponse.OPTIONAL
    )
    for service in ("answer_callback_query", "edit_message"):
        hass.services.async_register("telegram_bot", service, record)
    hass.services.async_register("evisitor", "check_in_person", record)
    return calls


def _reply_to_prompt(hass: HomeAssistant, call: ServiceCall, *, skip: bool = False) -> None:
    button = call.data["inline_keyboard"][0].split(", ")[int(skip)]
    hass.bus.async_fire(
        "telegram_callback",
        {"data": button.split(":", 1)[1], "id": "test-callback", "chat_id": 123},
    )


@pytest.mark.parametrize(
    ("outcome", "check_in_calls"),
    [
        ("success", False),
        ("failure", True),
        ("skip", False),
        ("timeout", False),
        ("already_in", False),
    ],
    indirect=["check_in_calls"],
)
async def test_telegram_check_in_reports_only_confirmed_outcome(
    hass: HomeAssistant, check_in_script, check_in_calls, outcome: str
) -> None:
    task = await check_in_script()
    if outcome == "timeout":
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=2))
        expected_prefix = ["send_message"]
    else:
        if outcome == "already_in":
            hass.states.async_set("binary_sensor.demo_user_checked_in", "on")
        _reply_to_prompt(hass, check_in_calls[0], skip=outcome == "skip")
        expected_prefix = ["send_message", "answer_callback_query"]

    if outcome == "failure":
        with pytest.raises(HomeAssistantError, match="Residence city missing"):
            await asyncio.wait_for(task, timeout=5)
    else:
        await asyncio.wait_for(task, timeout=5)

    prefix_length = len(expected_prefix)
    assert [call.service for call in check_in_calls[:prefix_length]] == expected_prefix
    remaining = check_in_calls[prefix_length:]
    assert [(call.service, call.data.get("message")) for call in remaining] == {
        "success": [
            ("check_in_person", None),
            ("edit_message", "*eVisitor*\n\nGuest checked in ✓"),
        ],
        "failure": [("check_in_person", None)],
        "skip": [("edit_message", "*eVisitor*\n\nGuest not checked in")],
        "timeout": [("edit_message", "*eVisitor*\n\nCheck-in request for Guest expired.")],
        "already_in": [("edit_message", "*eVisitor*\n\nGuest is already checked in.")],
    }[outcome]
    if outcome != "failure":
        assert check_in_calls[-1].data["message_id"] == 1
        assert check_in_calls[-1].data["inline_keyboard"] == []


async def test_telegram_check_in_ignores_reply_to_superseded_arrival(
    hass: HomeAssistant, check_in_script, check_in_calls
) -> None:
    old_task = await check_in_script()
    hass.states.async_set(PERSON, "not_home")
    new_task = await check_in_script()

    _reply_to_prompt(hass, check_in_calls[0])
    await asyncio.wait_for(old_task, timeout=5)
    assert not new_task.done()
    assert [call.service for call in check_in_calls] == [
        "send_message",
        "send_message",
        "answer_callback_query",
        "edit_message",
    ]
    assert check_in_calls[-1].data["message_id"] == 1
    assert "no longer matches their arrival" in check_in_calls[-1].data["message"]

    _reply_to_prompt(hass, check_in_calls[1])
    await asyncio.wait_for(new_task, timeout=5)
    assert [call.service for call in check_in_calls[-3:]] == [
        "answer_callback_query",
        "check_in_person",
        "edit_message",
    ]
    assert check_in_calls[-1].data["message_id"] == 2
