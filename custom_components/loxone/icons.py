# SPDX-FileCopyrightText: 2017-2026 Joachim Dehli and PyLoxone contributors
# SPDX-License-Identifier: Apache-2.0

"""The icons that controls have been given in Loxone Config.

The structure file names an icon as a path (``IconsFilled/house.svg``, or a
uuid with or without ``.svg``/``.png``) and the Miniserver delivers the file on
the logged-in websocket. Entities show the path as ``loxone_icon``; the
websocket command ``loxone/icon`` gives the frontend the file itself.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from pyloxone_api.exceptions import (LoxoneCommandError, LoxoneConnectionError,
                                     LoxoneTimeOutError)

from .const import DOMAIN

if TYPE_CHECKING:
    from .coordinator import LoxoneCoordinator

_LOGGER = logging.getLogger(__name__)

ICON_TIMEOUT = 10
# Loxone's own icons are at most a few kB; an uploaded picture can be larger.
MAX_ICON_SIZE = 512 * 1024
_PATH = re.compile(r"[\w-]+(?:[/.][\w-]+)*")
_SVG = re.compile(rb"\s*(?:<\?xml.*?\?>\s*|<!--.*?-->\s*|<!DOCTYPE[^>]*>\s*)*<svg[\s>]", re.DOTALL)


def icon_path(value: Any) -> str | None:
    """``value`` from the structure file as an icon path, else ``None``."""
    if not isinstance(value, str) or not _PATH.fullmatch(value):
        return None
    return value


def icon_content_type(data: bytes) -> str | None:
    """The type of an icon file by its content, ``None`` if it is not a picture."""
    if _SVG.match(data.removeprefix(b"\xef\xbb\xbf")):
        return "image/svg+xml"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    return None


def structure_icons(structure: dict) -> frozenset[str]:
    """All icons that the controls of a structure file name."""
    icons: set[str] = set()
    for control in (structure.get("controls") or {}).values():
        if not isinstance(control, dict):
            continue
        for item in (control, *(control.get("subControls") or {}).values()):
            if isinstance(item, dict) and (path := icon_path(item.get("defaultIcon"))):
                icons.add(path)
    return frozenset(icons)


async def _download(api, path: str) -> bytes:
    """Get a file from the Miniserver on the logged-in websocket.

    pyloxone-api has no public call for files. This takes the route that it
    uses for the structure file: the next reply that is a file. ``_bare_lock``
    keeps the other requests without an envelope away in the meantime.
    """
    async with api._bare_lock:
        if (
            not api.is_connected
            or not api._authenticated_event.is_set()
            or api._structure_waiter is not None
        ):
            raise LoxoneConnectionError("Not connected to the Miniserver")
        waiter = asyncio.get_running_loop().create_future()
        api._structure_waiter = waiter
        try:
            # Loxone does not support encrypted commands for icons.
            await api._send_text_command(path, encrypted=False)
            data = await waiter
        finally:
            # A new session may have put its own waiter here.
            if api._structure_waiter is waiter:
                api._structure_waiter = None
    if isinstance(data, str):
        # The library decodes text as UTF-8 and everything else as latin-1.
        data = data.encode("utf-8" if _SVG.match(data.encode("utf-8")) else "latin-1")
    return bytes(data)


class IconStore:
    """The icon files of one Miniserver, each downloaded once.

    An icon keeps its name as long as it is the same picture (Loxone,
    "Communicating with the Miniserver"), so a file never has to be read again.
    """

    def __init__(self, coordinator: LoxoneCoordinator) -> None:
        self._coordinator = coordinator
        self._files: dict[str, tuple[str, bytes]] = {}
        self._lock = asyncio.Lock()
        self._structure: dict | None = None
        self._known: frozenset[str] = frozenset()
        self._reported: set[str] = set()

    def add_reported(self, value: Any) -> None:
        """Allow an icon that a state names (the "Status" block)."""
        if path := icon_path(value):
            self._reported.add(path)

    def knows(self, path: str) -> bool:
        """Only what the Miniserver itself named as an icon can be asked for."""
        structure = self._coordinator.api.structure_file or {}
        if structure is not self._structure:
            self._structure = structure
            self._known = structure_icons(structure)
        return path in self._known or path in self._reported

    async def get(self, path: str) -> tuple[str, bytes]:
        """Content type and content of an icon."""
        async with self._lock:
            if path in self._files:
                return self._files[path]
            try:
                async with asyncio.timeout(ICON_TIMEOUT):
                    data = await _download(self._coordinator.api, path)
            except TimeoutError as err:
                raise LoxoneTimeOutError(f"No reply to {path}") from err
            content_type = icon_content_type(data)
            if content_type is None or len(data) > MAX_ICON_SIZE:
                raise ValueError(f"{path} is not a usable picture")
            self._files[path] = (content_type, data)
            return self._files[path]


@websocket_api.websocket_command(
    {vol.Required("type"): "loxone/icon", vol.Required("icon"): str}
)
@websocket_api.async_response
async def websocket_icon(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Send the file of an entity's ``loxone_icon`` to the frontend."""
    path = msg["icon"]
    for coordinator in hass.data.get(DOMAIN, {}).values():
        icons = getattr(coordinator, "icons", None)
        if icons is None or not icons.knows(path):
            continue
        try:
            content_type, data = await icons.get(path)
        except (
            LoxoneCommandError,
            LoxoneConnectionError,
            LoxoneTimeOutError,
            ValueError,
        ) as err:
            _LOGGER.debug("Could not get the icon %s: %s", path, err)
            connection.send_error(msg["id"], websocket_api.ERR_HOME_ASSISTANT_ERROR, str(err))
            return
        connection.send_result(
            msg["id"],
            {"content_type": content_type, "content": base64.b64encode(data).decode("ascii")},
        )
        return
    connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "No control has this icon")


@callback
def async_register(hass: HomeAssistant) -> None:
    """Register the websocket command."""
    websocket_api.async_register_command(hass, websocket_icon)
