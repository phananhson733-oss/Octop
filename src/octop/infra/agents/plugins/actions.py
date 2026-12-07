"""Plugin UI actions: let a plugin page run a plugin function as the signed-in user.

Plugins can register agent tools but cannot open HTTP routes, so a plugin page
had no way to write through the server with a trustworthy identity. A plugin
opts in by defining a module-level ``UI_ACTIONS`` mapping in its entry module::

    UI_ACTIONS = {"claim": claim}            # name -> callable(caller, args) -> dict

Each callable receives ``caller`` (``username``, ``user_id``, ``role``,
``is_admin``, taken from the verified session, never from the request body) and
the JSON ``args`` object, and returns a JSON-serialisable dict. Plain functions
run in a worker thread; coroutine functions are awaited. Business failures
should be returned in the dict; an exception is logged and becomes a 500.

These are separate from agent tools on purpose: a tool's arguments come from the
model, so a tool must never be trusted to say who is acting.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import sys
from collections.abc import Callable, Mapping
from typing import Any

from octop_harness.plugins import PluginRegistry

from octop.infra.errors import ErrorCode, OctopError
from octop.infra.users.identity import User

ACTIONS_ATTR = "UI_ACTIONS"
_log = logging.getLogger(__name__)


def _entry_module(plugin_id: str) -> Any:
    # octop_harness.plugins.loader imports the entry as ``harness_plugin_<id with - as _>``.
    return sys.modules.get(f"harness_plugin_{plugin_id.replace('-', '_')}")


def find_action(plugin_id: str, action: str) -> Callable[..., Any]:
    """The callable for ``action``; NOT_FOUND when the plugin is not loaded or has no such action."""
    if PluginRegistry().get(plugin_id) is None:
        raise OctopError(ErrorCode.NOT_FOUND, f"plugin {plugin_id!r} is not loaded")
    actions = getattr(_entry_module(plugin_id), ACTIONS_ATTR, None)
    fn: object = actions.get(action) if isinstance(actions, Mapping) else None
    if not callable(fn):
        raise OctopError(ErrorCode.NOT_FOUND, f"plugin {plugin_id!r} has no UI action {action!r}")
    return fn


def caller_of(user: User) -> dict[str, Any]:
    return {
        "username": user.username,
        "user_id": user.id,
        "role": user.role,
        "is_admin": user.is_admin,
    }


async def run_action(
    plugin_id: str, action: str, user: User, args: dict[str, Any]
) -> dict[str, Any]:
    fn = find_action(plugin_id, action)
    caller = caller_of(user)
    try:
        if inspect.iscoroutinefunction(fn):
            result = await fn(caller, args)
        else:
            result = await asyncio.get_running_loop().run_in_executor(None, fn, caller, args)
    except OctopError:
        raise
    except Exception as exc:
        _log.exception("plugin %s UI action %s failed", plugin_id, action)
        raise OctopError(ErrorCode.INTERNAL_ERROR, f"plugin action {action!r} failed") from exc
    if not isinstance(result, dict):
        _log.error(
            "plugin %s UI action %s returned %s, not a dict",
            plugin_id,
            action,
            type(result).__name__,
        )
        raise OctopError(ErrorCode.INTERNAL_ERROR, f"plugin action {action!r} returned no result")
    return result
