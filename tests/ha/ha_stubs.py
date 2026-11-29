"""Just enough of Home Assistant to import the integration's modules in a test.

The modules under test are loaded as the package `openneato_under_test`, whose
`__init__` is never run (the real one sets up platforms and needs a running
Home Assistant). Only what those modules import at module level is stubbed.
"""

from __future__ import annotations

import enum
import importlib
import pathlib
import sys
import types

PACKAGE = "openneato_under_test"
SOURCE = pathlib.Path(__file__).resolve().parents[2] / "custom_components" / "openneato"


def _module(name: str, **attrs) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    sys.modules[name] = module
    return module


class _Coordinator:
    """DataUpdateCoordinator, reduced to what OpenNeatoCoordinator touches."""

    def __init__(self, hass, logger, name=None, update_interval=None):
        self.hass = hass
        self.data = None

    def __class_getitem__(cls, _item):
        return cls

    async def async_request_refresh(self):
        self.data = await self._async_update_data()


class _Store:
    saved: dict[str, object] = {}

    def __init__(self, hass, version, key):
        self.key = key

    async def async_load(self):
        return _Store.saved.get(self.key)

    async def async_save(self, data):
        _Store.saved[self.key] = data


def _passthrough(*_args, **_kwargs):
    return lambda func: func


def install() -> None:
    if PACKAGE in sys.modules:
        return
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        _module(
            "aiohttp",
            ClientSession=object, ClientResponse=object,
            ClientConnectionError=type("ClientConnectionError", (Exception,), {}),
            ClientResponseError=type("ClientResponseError", (Exception,), {}),
        )
    try:
        import voluptuous  # noqa: F401
    except ImportError:
        _module("voluptuous", Required=lambda key: key, Optional=lambda key: key)

    _module("homeassistant")
    _module("homeassistant.core", HomeAssistant=object, callback=lambda func: func)
    _module("homeassistant.exceptions", HomeAssistantError=type("HomeAssistantError", (Exception,), {}))
    _module("homeassistant.components")
    _module(
        "homeassistant.components.vacuum",
        VacuumActivity=enum.Enum("VacuumActivity", "CLEANING PAUSED RETURNING DOCKED IDLE ERROR"),
    )
    _module(
        "homeassistant.components.websocket_api",
        websocket_command=_passthrough, async_response=lambda func: func,
        async_register_command=lambda *a: None, ActiveConnection=object,
    )
    sys.modules["homeassistant.components"].websocket_api = sys.modules[
        "homeassistant.components.websocket_api"
    ]
    _module("homeassistant.helpers")
    _module(
        "homeassistant.helpers.update_coordinator",
        DataUpdateCoordinator=_Coordinator,
        UpdateFailed=type("UpdateFailed", (Exception,), {}),
    )
    _module("homeassistant.helpers.event", async_track_time_interval=lambda *a: (lambda: None))
    _module("homeassistant.helpers.storage", Store=_Store)
    _module("homeassistant.helpers.config_validation", entity_id=str)
    _module("homeassistant.helpers.entity_registry")
    helpers = sys.modules["homeassistant.helpers"]
    helpers.config_validation = sys.modules["homeassistant.helpers.config_validation"]
    helpers.entity_registry = sys.modules["homeassistant.helpers.entity_registry"]

    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(SOURCE)]
    sys.modules[PACKAGE] = package


def load(name: str) -> types.ModuleType:
    """Import one of the integration's modules, e.g. load("coordinator")."""
    install()
    return importlib.import_module(f"{PACKAGE}.{name}")


Store = _Store
