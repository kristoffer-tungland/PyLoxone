"""Icons of controls: the ``loxone_icon`` attribute and ``/api/loxone/icon``."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from homeassistant.helpers import entity_registry as er
from pyloxone_api.exceptions import LoxoneConnectionError, LoxoneTimeOutError

from custom_components.loxone import icons
from custom_components.loxone.const import DOMAIN

SVG = '<svg width="24" viewBox="0 0 24 24"><path d="M0 0h24"/></svg>'
PNG = b"\x89PNG\r\n\x1a\n\x00\xff\x80"
ICON = "IconsFilled/house.svg"


class FakeApi:
    """What ``icons`` uses of the library's connection."""

    def __init__(self, reply=SVG, structure=None) -> None:
        self.reply = reply
        self.is_connected = True
        self.structure_file = structure or {"controls": {"a": {"defaultIcon": ICON}}}
        self.sent: list[tuple[str, bool]] = []
        self._bare_lock = asyncio.Lock()
        self._structure_waiter = None
        self._authenticated_event = asyncio.Event()
        self._authenticated_event.set()

    async def _send_text_command(self, command: str, encrypted: bool = False) -> None:
        self.sent.append((command, encrypted))
        if self.reply is not None:
            self._structure_waiter.set_result(self.reply)


def _store(api: FakeApi) -> icons.IconStore:
    return icons.IconStore(SimpleNamespace(api=api))


@pytest.mark.parametrize(
    "value", [None, "", 3, {"on": "x"}, "../data/LoxAPP3.json", "/a.svg", "a.svg?x=1", "jdev/sps/io/a b", "a//b", "a\n"]
)
def test_what_is_not_an_icon_path(value):
    assert icons.icon_path(value) is None


@pytest.mark.parametrize("value", [ICON, "00000000-0000-0020-2000000000000000.svg", "00000000-0000-0020-2000000000000000"])
def test_icon_paths(value):
    assert icons.icon_path(value) == value


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (SVG.encode(), "image/svg+xml"),
        (b'\xef\xbb\xbf<?xml version="1.0"?>\n<!-- x -->\n' + SVG.encode(), "image/svg+xml"),
        (PNG, "image/png"),
        (b"\xff\xd8\xff\xe0", "image/jpeg"),
        (b"<html><body><svg></svg></body></html>", None),
        (b"", None),
    ],
)
def test_content_type(data, expected):
    assert icons.icon_content_type(data) == expected


def test_structure_icons_include_subcontrols():
    structure = {
        "controls": {
            "a": {"defaultIcon": "a.svg", "subControls": {"a/1": {"defaultIcon": "b.svg"}}},
            "b": {"defaultIcon": None},
            "c": None,
        }
    }
    assert icons.structure_icons(structure) == {"a.svg", "b.svg"}


def test_a_reported_value_must_be_an_icon_path():
    store = _store(FakeApi())
    for value in (None, "", "../data/x", "a b"):
        store.add_reported(value)
        assert not store.knows(value)
    store.add_reported("a.svg")
    assert store.knows("a.svg")


async def test_downloads_once_and_not_encrypted():
    api = FakeApi()
    store = _store(api)
    results = await asyncio.gather(store.get(ICON), store.get(ICON))
    assert results == [("image/svg+xml", SVG.encode())] * 2
    assert api.sent == [(ICON, False)]
    assert api._structure_waiter is None


async def test_a_png_decoded_by_the_library_is_restored():
    assert await _store(FakeApi(PNG.decode("latin-1"))).get(ICON) == ("image/png", PNG)


async def test_no_reply_leaves_nothing_behind(monkeypatch):
    monkeypatch.setattr(icons, "ICON_TIMEOUT", 0.01)
    api = FakeApi(None)
    store = _store(api)
    with pytest.raises(LoxoneTimeOutError):
        await store.get(ICON)
    assert api._structure_waiter is None
    assert not api._bare_lock.locked()
    api.reply = SVG
    assert (await store.get(ICON))[0] == "image/svg+xml"


async def test_an_error_page_is_not_kept():
    api = FakeApi("<html><title>404</title></html>")
    store = _store(api)
    with pytest.raises(ValueError):
        await store.get(ICON)
    assert store._files == {}


@pytest.mark.parametrize("problem", ["offline", "not logged in", "structure file under way"])
async def test_does_not_ask_without_a_free_session(problem):
    api = FakeApi()
    waiter = None
    if problem == "offline":
        api.is_connected = False
    elif problem == "not logged in":
        api._authenticated_event.clear()
    else:
        waiter = api._structure_waiter = asyncio.get_running_loop().create_future()
    with pytest.raises(LoxoneConnectionError):
        await _store(api).get(ICON)
    assert api.sent == []
    assert api._structure_waiter is waiter


async def test_attribute_and_file(
    hass, loxapp3, mock_connection, mock_entry, setup_loxone_entry, hass_client, hass_client_no_auth, monkeypatch
):
    uuid, control = next((u, c) for u, c in loxapp3["controls"].items() if c["type"] == "Switch")
    meter_control = next(c for c in loxapp3["controls"].values() if c["type"] == "Meter")
    monkeypatch.setitem(control, "defaultIcon", ICON)
    monkeypatch.setitem(meter_control, "defaultIcon", "IconsFilled/meter.svg")
    await setup_loxone_entry(mock_entry)

    # Attributes only show once the entities have a value.
    for state_uuid in (*control["states"].values(), *meter_control["states"].values()):
        mock_connection.feed(state_uuid, 1)
    await hass.async_block_till_done()

    switch = er.async_get(hass).async_get_entity_id("switch", DOMAIN, uuid)
    assert hass.states.get(switch).attributes["loxone_icon"] == ICON
    # Every value of a meter has the icon; controls without one have no attribute.
    by_uuid = {
        state.attributes["uuid"]: state.attributes["loxone_icon"]
        for state in hass.states.async_all()
        if "loxone_icon" in state.attributes
    }
    meter_values = {meter_control["states"][key] for key in ("total", "totalNeg", "storage")}
    assert by_uuid[uuid] == ICON
    assert meter_values <= set(by_uuid) <= {uuid, *meter_control["states"].values()}
    assert {by_uuid[value] for value in meter_values} == {"IconsFilled/meter.svg"}

    asked = []

    async def download(api, path):
        asked.append(path)
        return SVG.encode()

    monkeypatch.setattr(icons, "_download", download)
    client = await hass_client()
    response = await client.get(f"/api/loxone/icon/{ICON}")
    assert response.status == 200
    assert response.content_type == "image/svg+xml"
    assert "sandbox" in response.headers["Content-Security-Policy"]
    assert await response.read() == SVG.encode()

    # Not a way to read other files or to send commands.
    for path in ("data/LoxAPP3.json", f"jdev/sps/io/{uuid}/on", "%2e%2e/data/LoxAPP3.json"):
        assert (await client.get(f"/api/loxone/icon/{path}")).status == 404
    assert asked == [ICON]

    async def failing(api, path):
        raise LoxoneConnectionError("Not connected")

    monkeypatch.setattr(icons, "_download", failing)
    response = await client.get("/api/loxone/icon/IconsFilled/meter.svg")
    assert response.status == 502

    # Only for users of Home Assistant.
    stranger = await hass_client_no_auth()
    assert (await stranger.get(f"/api/loxone/icon/{ICON}")).status == 401
