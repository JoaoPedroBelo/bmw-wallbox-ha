"""Which client is accepted as the wallbox, over real websocket connections."""

import asyncio
import contextlib
from unittest.mock import AsyncMock, patch

import pytest
import websockets

from custom_components.bmw_wallbox.config_flow import OptionsFlow
from custom_components.bmw_wallbox.coordinator import (
    BMWWallboxCoordinator,
    _id_from_path,
)

WALLBOX_ID = "DE*BMW*TEST123"
ON_CONNECT = (
    "_request_meter_values_on_connect",
    "async_configure_wallbox_for_pause_resume",
    "_recover_transaction_on_connect",
    "_apply_default_limit_on_connect",
    "_get_profiles_on_connect",
    "_read_config_on_connect",
)


@pytest.fixture
async def connect(hass, socket_enabled):
    """Factory: start a server for a config and return a function to connect to it."""
    servers, clients = [], []

    async def start(**config):
        coordinator = BMWWallboxCoordinator(
            hass, {"port": 0, "charge_point_id": WALLBOX_ID, **config}
        )
        for name in ON_CONNECT:
            setattr(coordinator, name, AsyncMock())
        server = await websockets.serve(
            coordinator._on_connect,
            "127.0.0.1",
            0,
            subprotocols=["ocpp2.0.1"],
            process_request=coordinator._process_request,
        )
        servers.append(server)
        port = next(iter(server.sockets)).getsockname()[1]

        async def client(path=f"/{WALLBOX_ID}", source="127.0.0.1", **kwargs):
            ws = await websockets.connect(
                f"ws://127.0.0.1:{port}{path}",
                subprotocols=["ocpp2.0.1"],
                local_addr=(source, 0),
                **kwargs,
            )
            clients.append(ws)
            return ws

        return coordinator, client

    yield start

    for ws in clients:
        with contextlib.suppress(Exception):
            await ws.close()
    for server in servers:
        server.close()
        await server.wait_closed()


async def _wait_for(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


async def _refused(client, **kwargs):
    """True when the client is turned away: in the handshake, or right after it
    with old websockets versions."""
    try:
        ws = await client(**kwargs)
    except websockets.exceptions.InvalidHandshake:
        return True
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(ws.wait_closed(), 2)
        return True
    return False


@pytest.mark.parametrize(
    "path",
    [
        "/DE*BMW*TEST123",
        "/DE%2ABMW%2ATEST123",
        "/ocpp/DE*BMW*TEST123/",
        "/de*bmw*test123?x=1",
    ],
)
def test_id_from_path(path):
    """Encoding, a path prefix, case and a query do not change the id."""
    assert _id_from_path(path) == WALLBOX_ID


def test_id_from_empty_path():
    """A url without an id gives an empty id."""
    assert _id_from_path("/") == ""


@pytest.mark.parametrize("path", ["/DE*BMW*TEST123", "/DE%2ABMW%2ATEST123"])
async def test_configured_id_is_accepted(connect, path):
    """The configured id is accepted, also when it is url encoded."""
    coordinator, client = await connect()
    await client(path=path)
    await _wait_for(lambda: coordinator.data["connected"])
    assert coordinator.charge_point.id == WALLBOX_ID


async def test_wrong_id_is_refused(connect, caplog):
    """After the wallbox has connected once, another id never gets in."""
    coordinator, client = await connect()
    ws = await client()
    await _wait_for(lambda: coordinator.data["connected"])
    charge_point = coordinator.charge_point

    assert await _refused(client, path="/OTHER")
    assert coordinator.charge_point is charge_point
    assert coordinator.data["connected"] is True
    assert "OTHER" in caplog.text

    # Nor while the wallbox is away
    await ws.close()
    await _wait_for(lambda: not coordinator.data["connected"])
    assert await _refused(client, path="/OTHER")
    assert coordinator.data["connected"] is False


async def test_id_written_differently_keeps_working(connect, caplog):
    """An installation whose id never matched is pinned, with a warning."""
    coordinator, client = await connect()
    ws = await client(path="/MY-BOX")
    await _wait_for(lambda: coordinator.data["connected"])
    await _wait_for(lambda: "MY-BOX" in caplog.text)
    await ws.close()
    await _wait_for(lambda: not coordinator.data["connected"])

    assert await _refused(client, path="/OTHER")
    await client(path="/MY-BOX")
    await _wait_for(lambda: coordinator.data["connected"])


async def test_configured_id_wins_over_another_id(connect):
    """A stranger that connects first cannot keep the real wallbox out."""
    coordinator, client = await connect()
    await client(path="/STRANGER", source="127.0.0.2")
    await _wait_for(lambda: coordinator.data["connected"])

    await client()
    await _wait_for(lambda: coordinator.charge_point.id == WALLBOX_ID)
    assert await _refused(client, path="/STRANGER", source="127.0.0.2")


async def test_other_address_is_refused_while_connected(connect):
    """The right id from another address does not replace a live wallbox."""
    coordinator, client = await connect()
    await client()
    await _wait_for(lambda: coordinator.data["connected"])
    charge_point = coordinator.charge_point

    assert await _refused(client, source="127.0.0.2")
    assert coordinator.charge_point is charge_point
    assert coordinator.data["connected"] is True


async def test_other_address_replaces_a_dead_connection(connect):
    """A wallbox that got a new address gets in once the old one is dead."""
    coordinator, client = await connect()
    await client()
    await _wait_for(lambda: coordinator.data["connected"])
    first = coordinator.charge_point

    with (
        patch.object(
            coordinator._connection,
            "ping",
            AsyncMock(return_value=asyncio.Event().wait()),
        ),
        patch(
            "custom_components.bmw_wallbox.coordinator.CONNECTION_PING_TIMEOUT", 0.05
        ),
    ):
        await client(source="127.0.0.2")
        await _wait_for(lambda: coordinator.charge_point is not first)
    assert coordinator.data["connected"] is True


async def test_reconnect_from_the_same_address(connect):
    """A reconnect is accepted at once; the old connection closing later does
    not mark the new one as disconnected."""
    coordinator, client = await connect()
    old = await client()
    await _wait_for(lambda: coordinator.data["connected"])
    first = coordinator.charge_point

    await client()
    await _wait_for(lambda: coordinator.charge_point is not first)
    await asyncio.wait_for(old.wait_closed(), 5)
    await asyncio.sleep(0.1)  # let the old handler finish
    assert coordinator.data["connected"] is True


async def test_allowed_address(connect):
    """Only the allowed address or network gets in."""
    coordinator, client = await connect(allowed_address="127.0.0.2")
    assert await _refused(client)
    assert coordinator.charge_point is None
    await client(source="127.0.0.2")
    await _wait_for(lambda: coordinator.data["connected"])

    coordinator, client = await connect(allowed_address="127.0.0.0/24")
    await client()
    await _wait_for(lambda: coordinator.data["connected"])


async def test_accepted_id_survives_a_restart(hass, hass_storage):
    """The accepted id is stored per config entry and loaded at start."""
    config = {"port": 0, "charge_point_id": WALLBOX_ID}
    coordinator = BMWWallboxCoordinator(hass, config, "entry1")
    coordinator._known_id = "MY-BOX"
    await coordinator._save_known_id()

    restarted = BMWWallboxCoordinator(hass, config, "entry1")
    await restarted._load_known_id()
    assert await restarted._refusal_reason("OTHER", "127.0.0.1") is not None
    assert await restarted._refusal_reason("MY-BOX", "127.0.0.1") is None
    assert await restarted._refusal_reason(WALLBOX_ID, "127.0.0.1") is None


@pytest.mark.parametrize(
    ("typed", "saved"),
    [
        ("192.168.1.50", "192.168.1.50"),
        (" 192.168.1.0/24 ", "192.168.1.0/24"),
        ("", ""),
        (None, ""),
        ("wallbox", None),
    ],
)
async def test_allowed_address_option(hass, mock_config_entry, typed, saved):
    """Addresses and networks are saved, anything else shows an error."""
    flow = OptionsFlow()
    try:
        flow.config_entry = mock_config_entry
    except (RuntimeError, AttributeError):
        flow._config_entry = mock_config_entry
    flow.hass = hass
    user_input = {"max_current": 16, "scan_interval": 10}
    if typed is not None:
        user_input["allowed_address"] = typed
    result = await flow.async_step_init(user_input)
    if saved is None:
        assert result["type"] == "form"
        assert result["errors"] == {"allowed_address": "invalid_address"}
    else:
        assert result["data"]["allowed_address"] == saved
