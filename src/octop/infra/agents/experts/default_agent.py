"""Bootstrap a first expert for a user.

Used by the setup wizard (pinned ``agent_id=main``), invite redeem, and
admin user creation. The template defaults to ``general-assistant`` and is
loaded from the expert market when it is not already in the local catalog.
A market miss does not fail the caller. A role template can also name a
published expert its accounts get.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from octop.infra.agents.experts.catalog import ExpertCatalog, build_create_spec_from_expert
from octop.infra.agents.experts.published_creation import (
    PublishedExpertInstallOptions,
    install_published_expert,
    published_welcome_message,
    require_published_expert,
    snapshot_welcome_message,
)
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.users.resource_policy import (
    POLICY_WORKSPACE_ROOT_DIR,
    effective_workspace_root_dir,
    role_default_assistant_off,
    role_default_knowledge_bases,
    role_default_model,
    role_default_published_experts,
    role_visible_nav,
)
from octop.infra.utils.host_dirs import host_fs_tree_root
from octop.infra.utils.locale import normalize_locale

logger = logging.getLogger(__name__)

DEFAULT_EXPERT_ID = "general-assistant"
SETUP_DEFAULT_AGENT_ID = "main"


def default_home_local_backend(*, root_dir: str | None = None) -> dict[str, Any]:
    """Same local backend as the dashboard create-from-expert default.

    Defaults to host filesystem root; pass *root_dir* when a user
    ``workspace_root_dir`` policy applies.
    """
    resolved = (root_dir or "").strip() or host_fs_tree_root()
    return {
        "type": "local_shell",
        "root_dir": resolved,
        "virtual_mode": True,
    }


def user_policy_workspace_root(server: Any, user_id: int) -> str | None:
    """Effective ``workspace_root_dir`` policy for *user_id*, or ``None``."""
    return effective_workspace_root_dir(
        server.services.user_policy_repo.get(user_id, POLICY_WORKSPACE_ROOT_DIR)
    )


def role_knowledge_base_ids(server: Any, user_id: int) -> list[str] | None:
    """Knowledge bases the user's role puts on a first expert, when still visible."""
    user = server.services.user_repo.get(user_id)
    if user is None:
        return None
    wanted = role_default_knowledge_bases(server.services.db, str(user.role))
    if not wanted:
        return None
    visible = {base.id for base in server.services.knowledge_repo.list_visible(user_id)}
    return [kb_id for kb_id in wanted if kb_id in visible] or None


async def bootstrap_default_agent(
    registry: Any,
    catalog: ExpertCatalog | None,
    *,
    user_id: int,
    locale: str = "zh",
    agent_id: str | None = None,
    root_dir: str | None = None,
    knowledge_base_ids: list[str] | None = None,
    expert_id: str | None = None,
) -> Any | None:
    """Create one expert for *user_id* when they have no agents yet.

    *expert_id* selects the catalog template (default ``general-assistant``).
    Returns the created agent row, or ``None`` when skipped (user already has
    agents, or ``main`` already exists when *agent_id* is ``main``).
    """
    template_id = (expert_id or "").strip() or DEFAULT_EXPERT_ID
    if agent_id == SETUP_DEFAULT_AGENT_ID and registry.get_row(SETUP_DEFAULT_AGENT_ID) is not None:
        return None
    if registry.list_agents(user_id):
        return None
    if catalog is None:
        raise OctopError(ErrorCode.DEFAULT_EXPERT_FAILED, "could not create default expert")
    expert = catalog.get(template_id)
    if expert is None:
        raise OctopError(
            ErrorCode.EXPERT_TEMPLATE_NOT_FOUND,
            "expert template not found",
        )
    loc = normalize_locale(locale)
    spec = build_create_spec_from_expert(
        expert_id=template_id,
        expert=expert,
        user_id=user_id,
        agent_id=agent_id,
        locale=loc,
        config_extra={"backend": default_home_local_backend(root_dir=root_dir)},
        knowledge_base_ids=knowledge_base_ids,
    )
    row = await registry.create(spec, defer_bootstrap=True)
    await _install_supplements(registry, row)
    return row


async def _install_supplements(registry: Any, row: Any) -> None:
    from octop.infra.agents.experts.supplements import install_supplements  # noqa: PLC0415

    agent_id = getattr(row, "agent_id", None)
    getter = getattr(registry, "workspace_for_agent", None)
    if agent_id is None or getter is None:
        return
    try:
        workspace = getter(agent_id)
    except Exception:
        logger.warning("skip supplement skills: workspace unavailable for %s", agent_id)
        return
    if workspace is None:
        return
    await install_supplements(workspace)


async def materialize_market_expert(server: Any, template_id: str) -> bool:
    """Ensure *template_id* is in the catalog, pulling it from the expert market.

    Returns False when the catalog already lacks it and the market cannot
    supply a package. Callers keep going; this must not block user creation.
    """
    template_id = template_id.strip()
    if not template_id:
        return False
    catalog = getattr(server, "expert_catalog", None)
    if catalog is not None and catalog.get(template_id) is not None:
        return True
    from octop.infra.market.http import portal_base  # noqa: PLC0415

    if not portal_base():
        logger.warning("skip expert template %s: market catalog is disabled", template_id)
        return False
    paths = getattr(server, "paths", None)
    cache = getattr(paths, "expert_market_dir", None) if paths is not None else None
    if cache is None or catalog is None:
        logger.warning("skip expert template %s: catalog cache is unavailable", template_id)
        return False
    from octop.infra.market import install_portal_expert  # noqa: PLC0415

    try:
        installed = await asyncio.to_thread(install_portal_expert, template_id, cache)
    except Exception as exc:
        logger.warning("expert template %s pull failed: %s", template_id, exc)
        return False
    if installed is None:
        logger.warning("expert template %s is not available from the market", template_id)
        return False
    catalog.refresh()
    if catalog.get(installed.expert_id) is None:
        logger.warning("expert template %s did not load after market install", template_id)
        return False
    return True


async def bootstrap_first_expert(
    server: Any,
    *,
    user_id: int,
    locale: str = "zh",
    agent_id: str | None = None,
    expert_id: str | None = None,
    knowledge_base_ids: list[str] | None = None,
) -> Any | None:
    """Pull *expert_id* from the market when needed, then create the first expert."""
    if server.app_runtime is None:
        logger.warning("skip default agent bootstrap: app_runtime not ready")
        return None
    template_id = (expert_id or "").strip() or DEFAULT_EXPERT_ID
    if not await materialize_market_expert(server, template_id):
        return None
    return await bootstrap_default_agent(
        server.app_runtime.agent_registry,
        server.expert_catalog,
        user_id=user_id,
        locale=locale,
        agent_id=agent_id,
        root_dir=user_policy_workspace_root(server, user_id),
        knowledge_base_ids=knowledge_base_ids,
        expert_id=template_id,
    )


async def try_bootstrap_default_agent(
    server: Any,
    *,
    user_id: int,
    locale: str = "zh",
    agent_id: str | None = None,
    expert_id: str | None = None,
) -> None:
    """Best-effort wrapper used by HTTP adapters (setup / invite / new user)."""
    try:
        user = server.user_manager.get_by_id(user_id)
        nav = role_visible_nav(server.services.db, user) if user is not None else None
        if nav is not None and "chat" not in nav and not user.permissions:
            # No chat page and no module (terminal, browser, ...) that runs on an agent:
            # an assistant would only take an expert slot.
            logger.info(
                "skip default agent bootstrap for user %s: no chat and no permissions", user_id
            )
            return
        if user is not None and role_default_assistant_off(server.services.db, user):
            logger.info("skip default agent bootstrap for user %s: role turns it off", user_id)
            return
        await bootstrap_first_expert(
            server,
            user_id=user_id,
            locale=locale,
            agent_id=agent_id,
            expert_id=expert_id,
            knowledge_base_ids=role_knowledge_base_ids(server, user_id),
        )
    except Exception as exc:  # pragma: no cover - logged; user creation should still succeed
        logger.warning("could not auto-create default agent for user %s: %s", user_id, exc)


async def install_role_published_expert(
    server: Any,
    *,
    user_id: int,
    expert_id: str,
    agent_id: str | None = None,
    prepared: tuple[Any, Path] | None = None,
    assignment_limit: int | None = None,
    reservation: tuple[str, str] | None = None,
) -> Any | None:
    """Give *user_id* an expert from the published template *expert_id*, once.

    Installs it the way the account would from the Experts page with the
    defaults left alone. Returns ``None`` when the account already has an
    expert made from it.
    """
    user = server.user_manager.get_by_id(user_id)
    if user is None:
        return None
    registry = server.app_runtime.agent_registry
    if any(row.published_expert_id == expert_id for row in registry.list_agents(user_id)):
        return None
    # Snapshots live in the control-plane database now; only a caller-staged copy is on disk.
    if prepared is not None:
        template = prepared[0]
        welcome_zh, welcome_en = await asyncio.to_thread(snapshot_welcome_message, prepared[1])
    else:
        template = require_published_expert(server.services, expert_id)
        welcome_zh, welcome_en = await asyncio.to_thread(
            published_welcome_message, server.services, expert_id
        )
    welcome = (welcome_zh or welcome_en) if normalize_locale(user.locale) == "zh" else welcome_en
    return await install_published_expert(
        services=server.services,
        registry=registry,
        user=user,
        expert_id=expert_id,
        prepared=prepared,
        assignment_limit=assignment_limit,
        reservation=reservation,
        defer_bootstrap=prepared is None,
        options=PublishedExpertInstallOptions(
            agent_id=agent_id,
            name=template.name,
            backend=default_home_local_backend(
                root_dir=user_policy_workspace_root(server, user_id)
            ),
            knowledge_base_ids=role_knowledge_base_ids(server, user_id),
            welcome_message=welcome or None,
            default_model=role_default_model(server.services.db, str(user.role)),
        ),
    )


async def try_install_role_published_expert(
    server: Any, *, user_id: int, expert_ids: list[str] | None = None
) -> bool:
    """Best-effort wrapper used by HTTP adapters. True when an expert was created.

    Installs each template the account's role names (or only *expert_ids*) that
    the account has no expert from; one failing template does not stop the rest.
    """
    if server.app_runtime is None:
        logger.warning("skip role default expert: app_runtime not ready")
        return False
    if expert_ids is None:
        user = server.user_manager.get_by_id(user_id)
        if user is None:
            return False
        expert_ids = role_default_published_experts(server.services.db, str(user.role))
    installed = False
    for expert_id in expert_ids:
        try:
            created = await install_role_published_expert(
                server, user_id=user_id, expert_id=expert_id
            )
        except Exception as exc:  # logged; the account or role change should still succeed
            logger.warning(
                "could not install role expert %s for user %s: %s", expert_id, user_id, exc
            )
            continue
        installed = installed or created is not None
    return installed


async def backfill_role_published_expert(server: Any, role_id: str, expert_ids: list[str]) -> int:
    """Install *expert_ids*, templates just added to the role, for the accounts already in it.

    Only the added ones, so saving the role does not bring back a copy an account
    deleted. Returns how many accounts got one.
    """
    installed = 0
    for row in server.services.user_repo.list(include_disabled=True):
        if str(row.role) != role_id:
            continue
        if await try_install_role_published_expert(
            server, user_id=int(row.id), expert_ids=expert_ids
        ):
            installed += 1
    return installed
