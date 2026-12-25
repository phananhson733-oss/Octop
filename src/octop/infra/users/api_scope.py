"""Role policy that confines an account's API access to one narrow product surface.

``visible_nav`` only hides dashboard pages, and many routes answer any signed-in
user. A role meant for outside customers sets ``api_scope`` so the server
refuses every ``/api`` route outside that surface, whatever the permissions.
The route lists live in ``octop.api.middleware.api_scope``.

Missing policy means unrestricted. An unknown stored value fails closed, and so
does a role that is gone: built-in roles always have a row, so a missing one is a
deleted role or a mistyped id, and its accounts must not fall back to full access.
"""

from __future__ import annotations

from typing import Any

from octop.infra.errors import ErrorCode, OctopError

POLICY_API_SCOPE = "api_scope"
# Only the Workbench's plugin pages (with ``allowed_plugin_ui``) and the account itself.
API_SCOPE_WORKBENCH = "workbench"
# Chat with the account's own experts and the SEO workbench, and the account itself.
API_SCOPE_CONSULTANT = "consultant"
API_SCOPES = frozenset({API_SCOPE_WORKBENCH, API_SCOPE_CONSULTANT})
# Stored value we cannot read: allow nothing beyond signing out.
API_SCOPE_NONE = "none"


def normalize_api_scope(raw: str | None) -> str | None:
    if raw is None or not raw.strip():
        return None
    scope = raw.strip()
    if scope not in API_SCOPES:
        raise OctopError(ErrorCode.FORBIDDEN, f"unknown api scope: {scope}", status=400)
    return scope


# Built-in tools a scoped account's agents never get, whatever their settings say: each
# runs commands, reaches the host or other accounts, or starts work outside the chat
# (``task`` subagents do not inherit ``tools_disabled``). Plugin tools are dropped too.
SCOPED_TOOLS_DISABLED = frozenset(
    {
        "execute",
        "task",
        "octop_api",
        "acp_runner",
        "browser_use",
        "desktop_screenshot",
        "send_file_to_user",
        "cronjob_create",
        "cronjob_update",
        "cronjob_delete",
        "cronjob_run_now",
        "cronjob_get",
        "cronjob_list",
    }
)


def role_api_scope(db: Any, user: Any) -> str | None:
    """The scope of the user's current role, read on every request."""
    if user.is_admin:
        return None
    return role_id_api_scope(db, str(user.role))


def role_id_api_scope(db: Any, role_id: str) -> str | None:
    """The scope of the role template *role_id*; a role that is gone allows nothing."""
    from octop.infra.db.repos.user_roles import UserRoleRepo

    role = UserRoleRepo(db).get(role_id)
    if role is None:
        return API_SCOPE_NONE
    if role.is_admin:
        return None
    raw = role.policy_value(POLICY_API_SCOPE)
    if raw is None:
        return None
    return raw if raw in API_SCOPES else API_SCOPE_NONE


def user_id_is_scoped(repos: Any, user_id: int | None) -> bool:
    """Whether the account *user_id* is confined by an ``api_scope``. Blocking (database)."""
    if user_id is None:
        return False
    user = repos.user_repo.get(user_id)
    # An account that is gone cannot sign in, so its agents are only reached by staff.
    if user is None:
        return False
    return role_id_api_scope(repos.db, str(user.role)) is not None
