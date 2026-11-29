"""WebSocket API backing the interactive replay card.

Two commands: one to list cleaning sessions, one to fetch a parsed session.
The card renders the returned data on a canvas at display refresh rate, so
all the CPU work (downloading, decompressing, building the coverage grid)
stays here on the server and happens exactly once per session.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er

from .const import (
    CONF_MAP_ROTATION_OFFSET,
    DOMAIN,
    LIVE_SESSION_TTL,
    MAP_DEFAULT_ROTATION_OFFSET,
)
from .replay import build_replay_session

_LOGGER = logging.getLogger(__name__)

# Parsed sessions are a few hundred KB each; keeping a handful means flipping
# back and forth in the session picker is instant instead of re-downloading
# from the robot every time.
CACHE_KEY = "replay_cache"
_CACHE_MAX = 4
# A session still being recorded grows, so it cannot sit in the cache above.
# It does get a short-lived copy: every dashboard with the card open polls
# the same live session, and without this each one would pull the whole
# JSONL off the bridge. Entries are (monotonic timestamp, parsed session),
# keyed like the main cache, and served while younger than LIVE_SESSION_TTL.
LIVE_CACHE_KEY = "replay_live_cache"


@callback
def async_register(hass: HomeAssistant) -> None:
    """Register the replay WebSocket commands (idempotent)."""
    websocket_api.async_register_command(hass, ws_list_sessions)
    websocket_api.async_register_command(hass, ws_get_session)
    websocket_api.async_register_command(hass, ws_delete_session)


class RobotNotFound(Exception):
    """Which robot a command meant could not be decided; the message says why."""


def _robots(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """The set-up robots, by config entry id."""
    entries: dict[str, Any] = hass.data.get(DOMAIN, {})
    # hass.data[DOMAIN] also holds our own module-level scratch keys.
    return {
        key: value
        for key, value in entries.items()
        if isinstance(value, dict) and "api" in value
    }


def _vacuum_entity(hass: HomeAssistant, entry_id: str) -> str | None:
    """The vacuum entity of a robot, which is how a card names it."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry_id):
        if entity.domain == "vacuum":
            return entity.entity_id
    return None


def _choices(hass: HomeAssistant, robots: dict[str, dict[str, Any]]) -> str:
    """One line per robot, so the card's error says what to put in its config."""
    lines = []
    for entry_id in robots:
        entry = hass.config_entries.async_get_entry(entry_id)
        title = entry.title if entry else entry_id
        vacuum = _vacuum_entity(hass, entry_id)
        lines.append(f"{title}: entity {vacuum or '(no vacuum entity)'}, entry_id {entry_id}")
    return "\n".join(lines)


def _resolve_entry(
    hass: HomeAssistant, entry_id: str | None, entity_id: str | None = None
) -> tuple[str, dict[str, Any]]:
    """Return (entry_id, entry_data) for the robot a command is about.

    A card names its robot by the vacuum entity (`entity`), or by config entry
    id (`entry_id`, kept for older cards). With one robot neither is needed;
    with several and neither given, the error lists them (issue #23).
    """
    robots = _robots(hass)
    if entity_id:
        entity = er.async_get(hass).async_get(entity_id)
        found = entity.config_entry_id if entity else None
        if found not in robots:
            raise RobotNotFound(
                f"{entity_id} is not an OpenNeato robot. Set entity to one of:\n{_choices(hass, robots)}"
            )
        return found, robots[found]
    if entry_id:
        data = robots.get(entry_id)
        if data is None:
            raise RobotNotFound(
                f"No OpenNeato config entry {entry_id}. Set entity to one of:\n{_choices(hass, robots)}"
            )
        return entry_id, data
    if not robots:
        raise RobotNotFound("No OpenNeato robot is set up")
    if len(robots) == 1:
        return next(iter(robots.items()))
    raise RobotNotFound(
        "Several OpenNeato robots are set up. Set entity to the robot's vacuum entity, one of:\n"
        + _choices(hass, robots)
    )


# How a clean can be lined up with the plan (LidarMapRunner.resolve). A clean
# served with any other source is in the robot's own frame, and the plan drawn
# behind it would be in a different one.
ON_THE_PLAN = frozenset({"merged", "fitted", "live", "dock"})


def _floorplan_payload(
    hass: HomeAssistant, entry_id: str, session: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Expose the background so the card draws the same plan the cameras do.

    Given a parsed session, the plan is only offered if that session is lined
    up with it: a clean the map could not place (another storey, a start away
    from the dock with nothing to fit yet) is drawn on an empty background
    rather than across a plan of somewhere else.

    A LIDAR-built map wins over a hand-calibrated image: it is drawn in the
    robot's own frame, so its origin and scale are exact rather than fitted,
    and it carries a view rotation derived from the walls, which stands it
    upright however the robot's frame happens to be oriented.

    Either way the stored image is a server-side path the browser can't load,
    so the card fetches it through one of our HTTP views.
    """
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None:
        return None
    if session is not None and session.get("alignment_source") not in ON_THE_PLAN:
        return None

    stored = hass.data.get(DOMAIN, {}).get(entry_id)
    mapper = stored.get("mapper") if isinstance(stored, dict) else None
    if mapper is not None and mapper.sessions:
        cal = mapper.calibration()
        if cal:
            offset = float(
                entry.options.get(CONF_MAP_ROTATION_OFFSET, MAP_DEFAULT_ROTATION_OFFSET)
            )
            return {
                # The session count busts the browser cache as the map improves.
                "url": f"/api/openneato/map/{entry_id}?v={mapper.sessions}",
                "originX": cal["origin_x"],
                "originY": cal["origin_y"],
                "rotation": 0.0,
                "scale": cal["scale"],
                "viewRotation": mapper.view_rotation(offset),
                "generated": True,
                "sessions": mapper.sessions,
            }

    # No hand-calibrated fallback any more: the plan the robot builds for
    # itself is the only one. A static image had to be aligned by hand and
    # went stale the moment the furniture moved.
    return None


@websocket_api.websocket_command(
    {
        vol.Required("type"): "openneato/sessions",
        vol.Optional("entry_id"): str,
        vol.Optional("entity_id"): cv.entity_id,
    }
)
@websocket_api.async_response
async def ws_list_sessions(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """List the robot's cleaning sessions, newest first."""
    try:
        entry_id, data = _resolve_entry(hass, msg.get("entry_id"), msg.get("entity_id"))
    except RobotNotFound as err:
        connection.send_error(msg["id"], "not_found", str(err))
        return

    coordinator = data["coordinator"]
    history = (coordinator.data or {}).get("history")
    if not isinstance(history, list):
        connection.send_error(msg["id"], "unavailable", "No cleaning history available")
        return

    sessions = [
        {
            "name": item.get("name"),
            "size": item.get("size"),
            "recording": bool(item.get("recording")),
            "session": item.get("session"),
            "summary": item.get("summary"),
        }
        for item in history
        if isinstance(item, dict) and item.get("name")
    ]
    # The firmware returns files in directory order; sort by session start so
    # the picker reads chronologically regardless of filesystem layout.
    sessions.sort(key=lambda s: _session_start(s), reverse=True)

    connection.send_result(
        msg["id"],
        {
            "entry_id": entry_id,
            "sessions": sessions,
            "floorplan": _floorplan_payload(hass, entry_id),
        },
    )


def _session_start(session: dict[str, Any]) -> float:
    """Session start epoch, falling back to the numeric filename prefix."""
    info = session.get("session")
    if isinstance(info, dict) and info.get("time"):
        return float(info["time"])
    try:
        return float(str(session.get("name", "")).split(".", 1)[0])
    except ValueError:
        return 0.0


@websocket_api.websocket_command(
    {
        vol.Required("type"): "openneato/session",
        vol.Required("name"): str,
        vol.Optional("entry_id"): str,
        vol.Optional("entity_id"): cv.entity_id,
    }
)
@websocket_api.async_response
async def ws_get_session(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Download and parse one cleaning session for playback."""
    try:
        entry_id, data = _resolve_entry(hass, msg.get("entry_id"), msg.get("entity_id"))
    except RobotNotFound as err:
        connection.send_error(msg["id"], "not_found", str(err))
        return
    name = msg["name"]
    coordinator = data["coordinator"]

    domain_data = hass.data.setdefault(DOMAIN, {})
    cache: dict[tuple[str, str], dict[str, Any]] = domain_data.setdefault(CACHE_KEY, {})
    runner = data.get("mapper")
    cached = cache.get((entry_id, name))
    # A clean cached before it had its alignment (the card fetches the moment a
    # clean ends; the map merges it a little later) is parsed again once the
    # alignment it would be drawn with has changed.
    if cached is not None and runner is not None:
        align_now, _source = runner.resolve(name)
        if list(align_now or ()) != list(cached.get("alignment") or ()):
            cache.pop((entry_id, name), None)
            cached = None
    if cached is not None:
        connection.send_result(
            msg["id"],
            {**cached, "floorplan": _floorplan_payload(hass, entry_id, cached), "recording": False},
        )
        return

    live_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = domain_data.setdefault(
        LIVE_CACHE_KEY, {}
    )
    was_recording = _is_recording(coordinator, name)
    if was_recording:
        live = live_cache.get((entry_id, name))
        if live is not None and time.monotonic() - live[0] < LIVE_SESSION_TTL:
            connection.send_result(
                msg["id"],
                {**live[1], "floorplan": _floorplan_payload(hass, entry_id, live[1]), "recording": True},
            )
            return

    try:
        raw = await data["api"].get_history_session(name)
    except Exception as err:  # noqa: BLE001 -- surface any fetch failure to the card
        _LOGGER.warning("Replay: failed to fetch session %s: %s", name, err)
        connection.send_error(msg["id"], "fetch_failed", str(err))
        return

    # Serve the run in the map's frame, not the robot's frame of the day
    align, source = runner.resolve(name, was_recording) if runner is not None else (None, "none")

    # Coverage-grid construction is CPU-bound; keep it off the event loop.
    try:
        parsed = await hass.async_add_executor_job(
            build_replay_session, raw, name, align
        )
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Replay: failed to parse session %s", name)
        connection.send_error(msg["id"], "parse_failed", str(err))
        return

    if not parsed.get("path"):
        connection.send_error(msg["id"], "empty_session", "Session contains no pose data")
        return
    # Which alignment the run is drawn with, so the card can say while a live
    # clean is still settling (see LidarMapRunner.resolve)
    parsed["alignment_source"] = source
    parsed["alignment"] = list(align) if align else None

    # Evaluated now rather than before the fetch: the session may have
    # completed while we were downloading it, and the flag the card gets
    # must describe the data it is being handed.
    recording = _is_recording(coordinator, name)
    if recording:
        live_cache[(entry_id, name)] = (time.monotonic(), parsed)
    else:
        live_cache.pop((entry_id, name), None)
        # Only completed sessions are worth keeping -- a recording one grows.
        # If it completed *during* this download the bytes we hold predate
        # the firmware closing the file (no summary), so cache nothing: the
        # card's final fetch re-downloads the closed file.
        if not was_recording:
            if len(cache) >= _CACHE_MAX:
                cache.pop(next(iter(cache)))
            cache[(entry_id, name)] = parsed

    connection.send_result(
        msg["id"],
        {**parsed, "floorplan": _floorplan_payload(hass, entry_id, parsed), "recording": recording},
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "openneato/delete_session",
        vol.Required("name"): str,
        vol.Optional("entry_id"): str,
        vol.Optional("entity_id"): cv.entity_id,
    }
)
@websocket_api.async_response
async def ws_delete_session(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Delete one recorded session from the robot.

    For a run that went wrong -- the robot was picked up, the LIDAR was
    blocked, the map came out half-drawn -- so the bad replay stops cluttering
    the picker.

    Note this does NOT unpick the session's contribution to the accumulated
    wall map: `LidarMap` merges hit counts, and once merged a session's cells
    are indistinguishable from every other session's. Deleting a bad session
    stops it being replayed; it does not un-draw its walls.
    """
    try:
        entry_id, data = _resolve_entry(hass, msg.get("entry_id"), msg.get("entity_id"))
    except RobotNotFound as err:
        connection.send_error(msg["id"], "not_found", str(err))
        return
    name = msg["name"]

    # Refuse while the robot is still writing to it: the firmware would be
    # appending to a file we just unlinked.
    if _is_recording(data["coordinator"], name):
        connection.send_error(
            msg["id"], "recording", "That session is still being recorded"
        )
        return

    try:
        await data["api"].delete_history_session(name)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Replay: failed to delete session %s: %s", name, err)
        connection.send_error(msg["id"], "delete_failed", str(err))
        return

    # Drop it from both session caches so a later request cannot serve a
    # session the robot no longer has.
    domain_data = hass.data.setdefault(DOMAIN, {})
    domain_data.setdefault(CACHE_KEY, {}).pop((entry_id, name), None)
    domain_data.setdefault(LIVE_CACHE_KEY, {}).pop((entry_id, name), None)

    # Refresh so the picker's next listing no longer offers it. The
    # coordinator treats this as a full fetch, so history is re-read now
    # rather than on its next slow tick.
    await data["coordinator"].async_request_refresh()

    _LOGGER.info("Replay: deleted session %s", name)
    connection.send_result(msg["id"], {"deleted": name})


def _is_recording(coordinator: Any, name: str) -> bool:
    """True while the robot is still appending to this session file."""
    history = (coordinator.data or {}).get("history")
    if not isinstance(history, list):
        return False
    return any(
        isinstance(item, dict) and item.get("name") == name and item.get("recording")
        for item in history
    )
