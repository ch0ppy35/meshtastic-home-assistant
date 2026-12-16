# SPDX-FileCopyrightText: 2026 @ch0ppy35
#
# SPDX-License-Identifier: MIT

"""Tests for reporting messages sent by this Home Assistant instance."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import Context
from pytest_homeassistant.common import async_capture_events

from custom_components.meshtastic.api import (
    ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID,
    ATTR_EVENT_MESHTASTIC_API_DATA,
    ATTR_EVENT_MESHTASTIC_API_NODE,
    EVENT_MESHTASTIC_API_TEXT_MESSAGE_OUT,
    EVENT_MESHTASTIC_API_TEXT_MESSAGE_SENT,
    MeshtasticApiClient,
    MeshtasticApiClientError,
    _resolve_text_destination,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from homeassistant.core import HomeAssistant

GATEWAY_NODE_ID = 111
PEER_NODE_ID = 42
ENTRY_ID = "entry1"
PACKET_ID = 0x1234


class StubApiClient(MeshtasticApiClient):
    """A client wired to a stub interface, bypassing connection setup."""

    def __init__(self, hass: HomeAssistant, interface: AsyncMock, own_node: dict[str, Any]) -> None:
        self._hass = hass
        self._config_entry_id = ENTRY_ID
        self._interface = interface
        self._own_node = own_node

    def get_own_node(self) -> dict[str, Any]:
        return self._own_node


def radio(*, then_raise: BaseException | None = None) -> Callable[..., Awaitable[None]]:
    """Stand in for the radio: hand the packet over, then optionally fail waiting on the ack."""

    async def send_text_message(
        text: str,  # noqa: ARG001
        *,
        on_message_sent: Callable[[Any], Awaitable[None]] | None = None,
        **kwargs: Any,  # noqa: ARG001
    ) -> None:
        if on_message_sent is not None:
            await on_message_sent(Mock(mesh_packet=Mock(id=PACKET_ID)))
        if then_raise is not None:
            raise then_raise

    return send_text_message


@pytest.fixture
def interface() -> AsyncMock:
    interface = AsyncMock()
    interface.send_text_message.side_effect = radio()
    return interface


@pytest.fixture
def client(hass: HomeAssistant, interface: AsyncMock) -> StubApiClient:
    return StubApiClient(hass, interface, {"num": GATEWAY_NODE_ID})


@pytest.mark.parametrize(
    ("destination_id", "channel_index", "expected"),
    [
        # A broadcast without an explicit channel lands on the primary channel, because an
        # unset channel index leaves the protobuf default of 0.
        ("^all", None, {"node": None, "channel": 0}),
        ("^all", 0, {"node": None, "channel": 0}),
        ("^all", 2, {"node": None, "channel": 2}),
        (None, None, {"node": None, "channel": 0}),
        (0xFFFFFFFF, None, {"node": None, "channel": 0}),
        # Anything addressed at a node is a direct message, mirroring how received
        # messages are classified.
        ("!0000002a", None, {"node": PEER_NODE_ID, "channel": None}),
        (PEER_NODE_ID, None, {"node": PEER_NODE_ID, "channel": None}),
        (PEER_NODE_ID, 3, {"node": PEER_NODE_ID, "channel": None}),
    ],
)
def test_resolve_text_destination(
    destination_id: int | str | None, channel_index: int | None, expected: dict[str, int | None]
) -> None:
    assert _resolve_text_destination(destination_id, channel_index) == expected


async def test_send_text_reports_broadcast(hass: HomeAssistant, client: StubApiClient) -> None:
    out_events = async_capture_events(hass, EVENT_MESHTASTIC_API_TEXT_MESSAGE_OUT)
    sent_events = async_capture_events(hass, EVENT_MESHTASTIC_API_TEXT_MESSAGE_SENT)

    assert await client.send_text("on my way", channel_index=2) is True
    await hass.async_block_till_done()

    expected = {
        ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: ENTRY_ID,
        ATTR_EVENT_MESHTASTIC_API_NODE: GATEWAY_NODE_ID,
        ATTR_EVENT_MESHTASTIC_API_DATA: {
            "from": GATEWAY_NODE_ID,
            "to": {"node": None, "channel": 2},
            "gateway": GATEWAY_NODE_ID,
            "message": "on my way",
            "reply_id": None,
            "is_reaction": False,
        },
        "message_id": PACKET_ID,
    }
    # upstream's event drives the logbook; this fork's event is kept for automations built on it
    assert [e.data for e in out_events] == [expected]
    assert [e.data for e in sent_events] == [expected]


async def test_send_text_reports_direct_message(hass: HomeAssistant, client: StubApiClient) -> None:
    events = async_capture_events(hass, EVENT_MESHTASTIC_API_TEXT_MESSAGE_OUT)

    assert await client.send_text("psst", destination_id=PEER_NODE_ID) is True
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data[ATTR_EVENT_MESHTASTIC_API_DATA]["to"] == {"node": PEER_NODE_ID, "channel": None}


async def test_send_text_to_a_node_id_string_reports_direct_message(hass: HomeAssistant, client: StubApiClient) -> None:
    """A `!hex` destination is a node, not a channel, and is reported with its numeric id."""
    events = async_capture_events(hass, EVENT_MESHTASTIC_API_TEXT_MESSAGE_OUT)

    assert await client.send_text("psst", destination_id=f"!{PEER_NODE_ID:08x}") is True
    await hass.async_block_till_done()

    assert events[0].data[ATTR_EVENT_MESHTASTIC_API_DATA]["to"] == {"node": PEER_NODE_ID, "channel": None}


async def test_send_text_without_destination_reports_primary_channel(
    hass: HomeAssistant, client: StubApiClient
) -> None:
    events = async_capture_events(hass, EVENT_MESHTASTIC_API_TEXT_MESSAGE_OUT)

    assert await client.send_text("anyone about?") is True
    await hass.async_block_till_done()

    assert events[0].data[ATTR_EVENT_MESHTASTIC_API_DATA]["to"] == {"node": None, "channel": 0}


async def test_send_text_propagates_context(hass: HomeAssistant, client: StubApiClient) -> None:
    """The caller's context must survive so a sender can correlate its own log entry."""
    out_events = async_capture_events(hass, EVENT_MESHTASTIC_API_TEXT_MESSAGE_OUT)
    sent_events = async_capture_events(hass, EVENT_MESHTASTIC_API_TEXT_MESSAGE_SENT)
    context = Context()

    assert await client.send_text("hello", context=context) is True
    await hass.async_block_till_done()

    assert out_events[0].context.id == context.id
    assert sent_events[0].context.id == context.id


async def test_send_text_reports_on_acknowledgement_timeout(
    hass: HomeAssistant, client: StubApiClient, interface: AsyncMock
) -> None:
    """The 30s timeout is on the ack, not the transmission, so a handed-over message was still sent."""
    interface.send_text_message.side_effect = radio(then_raise=TimeoutError())
    events = async_capture_events(hass, EVENT_MESHTASTIC_API_TEXT_MESSAGE_OUT)

    assert await client.send_text("did it land?") is False
    await hass.async_block_till_done()

    assert len(events) == 1


async def test_send_text_does_not_report_failed_transmission(
    hass: HomeAssistant, client: StubApiClient, interface: AsyncMock
) -> None:
    interface.send_text_message.side_effect = OSError("radio is gone")
    events = async_capture_events(hass, EVENT_MESHTASTIC_API_TEXT_MESSAGE_OUT)

    with pytest.raises(MeshtasticApiClientError):
        await client.send_text("into the void")
    await hass.async_block_till_done()

    assert events == []


async def test_send_text_does_not_report_when_own_node_is_unknown(hass: HomeAssistant, interface: AsyncMock) -> None:
    client = StubApiClient(hass, interface, {})
    events = async_capture_events(hass, EVENT_MESHTASTIC_API_TEXT_MESSAGE_OUT)

    assert await client.send_text("too early") is True
    await hass.async_block_till_done()

    assert events == []
