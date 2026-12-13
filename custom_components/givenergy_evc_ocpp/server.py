"""Embedded websocket listener for inbound OCPP traffic."""

from __future__ import annotations

import asyncio
import logging

from aiohttp import web
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .charge_point import GivEnergyChargePointSession
from .hub import GivEnergyChargePointHub
from .const import DEFAULT_LISTEN_HOST, WEBSOCKET_SUBPROTOCOL
from .coordinator import GivEnergyEvcCoordinator

_LOGGER = logging.getLogger(__name__)

# How long an early connection waits for entry setup to finish before it is
# turned away (the charger simply retries).
READY_WAIT_TIMEOUT = 60


class GivEnergyOcppServer:
    """Manage the dedicated inbound OCPP websocket listener."""

    def __init__(
        self,
        hass: HomeAssistant,
        hub: GivEnergyChargePointHub,
    ) -> None:
        """Initialise the listener."""

        self.hass = hass
        self.hub = hub
        self._app = web.Application()
        self._app.router.add_get("/", self._async_handle_websocket)
        self._app.router.add_get("/{charge_point_id:.*}", self._async_handle_websocket)
        self._runner: web.AppRunner | None = None
        self._site: web.BaseSite | None = None
        self._sessions: dict[str, GivEnergyChargePointSession] = {}
        self._ready = asyncio.Event()

    def set_ready(self) -> None:
        """Start handling connections once entity platforms are in place."""

        self._ready.set()

    async def async_start(self) -> None:
        """Bind the websocket listener.

        Connections are accepted at the socket level immediately but are not
        handled until set_ready() is called, so the port can be claimed before
        the rest of the entry is set up.
        """

        self._ready.clear()
        runner = web.AppRunner(self._app, access_log=None)
        await runner.setup()
        site = web.TCPSite(
            runner,
            host=DEFAULT_LISTEN_HOST,
            port=self.hub.primary_coordinator.listen_port,
        )
        try:
            await site.start()
        except BaseException:
            await runner.cleanup()
            raise
        self._runner = runner
        self._site = site
        _LOGGER.info(
            "Listening for GivEnergy EVC OCPP connections on %s:%s",
            DEFAULT_LISTEN_HOST,
            self.hub.primary_coordinator.listen_port,
        )

    async def async_stop(self) -> None:
        """Stop the websocket listener."""

        self._ready.clear()
        for session in list(self._sessions.values()):
            await session.async_close()
        self._sessions.clear()

        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def async_disconnect_charge_point(self, charge_point_id: str) -> None:
        """Close a specific connected charger session if present."""

        session = self._sessions.pop(charge_point_id, None)
        if session is not None:
            await session.async_close("Charge point removed from Home Assistant")
            await session.coordinator.async_connection_closed()

    async def async_reconnect_charge_point(
        self, coordinator: GivEnergyEvcCoordinator
    ) -> None:
        """Close a charger's websocket sessions so it reconnects.

        Every open session for the coordinator is closed, which covers a
        stale session left behind by a charger that connected without an ID.
        The listener and other chargers' sessions are not touched.
        """

        sessions = [
            session
            for session in self._sessions.values()
            if session.coordinator is coordinator and not session.websocket.closed
        ]
        if not sessions:
            raise HomeAssistantError("The GivEnergy charger is not currently connected")

        for session in sessions:
            await session.async_close("Reconnect requested from Home Assistant")

    async def async_send_call(
        self, charge_point_id: str | None, action: str, payload: dict, timeout: int
    ) -> dict[str, object]:
        """Send an outbound OCPP call through the active session."""

        if charge_point_id:
            session = self._sessions.get(charge_point_id)
            if session is None:
                raise HomeAssistantError(
                    f"GivEnergy charger {charge_point_id} is not currently connected"
                )
            return await session.async_call(action, payload, timeout=timeout)

        if len(self._sessions) == 1:
            return await next(iter(self._sessions.values())).async_call(
                action, payload, timeout=timeout
            )

        raise HomeAssistantError("No target charger was specified for the OCPP command")

    async def _async_handle_websocket(self, request: web.Request) -> web.StreamResponse:
        """Accept a websocket request from the charger."""

        if not self._ready.is_set():
            try:
                await asyncio.wait_for(self._ready.wait(), READY_WAIT_TIMEOUT)
            except TimeoutError:
                return web.Response(status=503, text="Integration is starting")

        candidate_id = request.match_info.get("charge_point_id", "").strip("/") or None
        local_host = None
        if request.transport is not None:
            sockname = request.transport.get_extra_info("sockname")
            if isinstance(sockname, tuple) and sockname:
                local_host = str(sockname[0])

        remote_host = request.remote or None

        coordinator = self.hub.coordinator_for_connection(candidate_id)

        if candidate_id:
            existing_session = self._sessions.get(candidate_id)
            if existing_session is not None and not existing_session.websocket.closed:
                await existing_session.async_close("Replacing existing OCPP session")

        websocket = web.WebSocketResponse(protocols=(WEBSOCKET_SUBPROTOCOL,), heartbeat=15)
        await websocket.prepare(request)

        if websocket.ws_protocol != WEBSOCKET_SUBPROTOCOL:
            _LOGGER.warning(
                "Charger connected without negotiating %s; continuing anyway",
                WEBSOCKET_SUBPROTOCOL,
            )

        session = GivEnergyChargePointSession(
            self.hass, websocket, coordinator, candidate_id
        )
        session_key = candidate_id or f"pending:{id(session)}"
        self._sessions[session_key] = session
        await coordinator.async_connection_opened(candidate_id, local_host, remote_host)
        await self.hub.async_note_discovered_charge_point(coordinator)

        try:
            await session.run()
        finally:
            if self._sessions.get(session_key) is session:
                self._sessions.pop(session_key, None)
                await coordinator.async_connection_closed()

        return websocket
