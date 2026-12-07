"""Plugin with UI actions for tests (``UI_ACTIONS``)."""

from __future__ import annotations

from typing import Any

from octop_harness.plugins import PluginContext


def whoami(caller: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    return {"caller": caller, "args": args}


async def later(caller: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    return {"async": True, "username": caller["username"]}


def boom(caller: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    raise RuntimeError("secret detail that must not reach the client")


def not_a_dict(caller: dict[str, Any], args: dict[str, Any]) -> Any:
    return ["nope"]


UI_ACTIONS = {"whoami": whoami, "later": later, "boom": boom, "not_a_dict": not_a_dict}


def setup(ctx: PluginContext) -> None:
    return None
