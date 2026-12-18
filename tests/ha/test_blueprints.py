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
from pathlib import Path

import pytest

from homeassistant.components.automation.config import async_validate_config_item
from homeassistant.components.blueprint.models import Blueprint, BlueprintInputs
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.script import Script
from homeassistant.helpers.script_variables import ScriptVariables
from homeassistant.util import yaml as ha_yaml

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


@pytest.mark.parametrize("outcome", ["success", "failure", "skip"])
async def test_telegram_check_in_reports_only_confirmed_outcome(
    hass: HomeAssistant, outcome: str
) -> None:
    path = BLUEPRINT_DIR / "auto_check_in.yaml"
    blueprint = Blueprint(
        ha_yaml.load_yaml(str(path)),
        expected_domain="automation",
        path=str(path),
        schema=BLUEPRINT_SCHEMA,
    )
    person = "person.demo_user"
    inputs = BlueprintInputs(
        blueprint,
        {
            "use_blueprint": {
                "path": path.name,
                "input": {
                    "person": [person],
                    "platform": "telegram",
                    "telegram_chat_id": "123",
                },
            },
            "alias": "test",
        },
    )
    config = await async_validate_config_item(hass, "test", inputs.async_substitute())
    assert config is not None
    calls: list[tuple[str, str | None]] = []

    async def record(call: ServiceCall) -> None:
        calls.append((call.service, call.data.get("message")))
        if call.service == "check_in_person" and outcome == "failure":
            raise HomeAssistantError("Residence city missing")

    for service in ("send_message", "answer_callback_query", "edit_message"):
        hass.services.async_register("telegram_bot", service, record)
    hass.services.async_register("evisitor", "check_in_person", record)
    script_vars = config["variables"]
    assert isinstance(script_vars, ScriptVariables)
    hass.states.async_set(person, "home", {"friendly_name": "Guest"})
    rendered = script_vars.async_render(
        hass, {"trigger": {"entity_id": person, "to_state": hass.states.get(person)}}
    )
    script = Script(hass, config["actions"], "test", "automation")
    task = asyncio.create_task(script.async_run(rendered, context=Context()))
    try:
        async with asyncio.timeout(5):
            while not hass.bus.async_listeners().get("telegram_callback"):
                assert not task.done(), "Script stopped before listening for callbacks"
                await asyncio.sleep(0.01)
        action = "skip" if outcome == "skip" else "check_in"
        hass.bus.async_fire(
            "telegram_callback",
            {
                "data": f"/evisitor_{action}_{person}",
                "id": "test-callback",
                "chat_id": 123,
                "message": {"message_id": 1},
            },
        )
        if outcome == "failure":
            with pytest.raises(HomeAssistantError, match="Residence city missing"):
                await asyncio.wait_for(task, timeout=5)
        else:
            await asyncio.wait_for(task, timeout=5)
    finally:
        if not task.done():
            await script.async_stop()
        await asyncio.gather(task, return_exceptions=True)

    assert [service for service, _ in calls[:2]] == [
        "send_message",
        "answer_callback_query",
    ]
    assert calls[2:] == {
        "success": [
            ("check_in_person", None),
            ("edit_message", "*eVisitor*\n\nGuest checked in ✓"),
        ],
        "failure": [("check_in_person", None)],
        "skip": [("edit_message", "*eVisitor*\n\nGuest not checked in")],
    }[outcome]
