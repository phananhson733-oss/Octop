"""HTTP side of the ``seo_access`` role policy (``role_seo_read_only``).

A read-only account reaches only the projects its experts work on. On those it may make
every GET except the two that list all connected Google properties, run the Google
queries (sent as POST), and save reports. Every other write, paid or not, answers 403.
"""

from __future__ import annotations

from typing import Any

from fastapi import Depends, Request

from octop.api.deps import current_user, get_server
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.seo.service import SeoService
from octop.infra.server import OctopServer
from octop.infra.users.identity import User

_PREFIX = "/api/seo"
_PROJECT = "/projects/{project_id}"

# Route templates (below ``/api/seo``) a read-only account may call besides GETs.
_READ_ONLY_WRITES = frozenset(
    {
        ("POST", _PROJECT + "/gsc/report"),
        ("POST", _PROJECT + "/gsc/table"),
        ("POST", _PROJECT + "/gsc/inspect"),
        ("POST", _PROJECT + "/ga4/overview"),
        ("POST", _PROJECT + "/ga4/report"),
        ("POST", _PROJECT + "/report-contexts"),
        ("POST", _PROJECT + "/reports"),
    }
)
# GETs a read-only account may not make: they list every site of the connected Google
# accounts, which only binding a property needs.
_READ_ONLY_HIDDEN = frozenset(
    {
        ("GET", _PROJECT + "/gsc/sites"),
        ("GET", _PROJECT + "/ga4/properties"),
    }
)


def read_only_allows(method: str, template: str) -> bool:
    """Whether a read-only account may call the route ``template`` (below ``/api/seo``)."""
    method = "GET" if method == "HEAD" else method
    if (method, template) in _READ_ONLY_HIDDEN:
        return False
    return method == "GET" or (method, template) in _READ_ONLY_WRITES


async def seo_read_only_guard(
    request: Request,
    user: User = Depends(current_user),
    server: OctopServer = Depends(get_server),
) -> None:
    """Router dependency that enforces ``seo_access=read_only``; others pass through."""
    assert server.services is not None
    service = SeoService(server.services.repos)
    if not await service.read_only(user):
        return
    route: Any = request.scope.get("route")
    template = str(getattr(route, "path", ""))
    template = template.removeprefix(_PREFIX)
    if not read_only_allows(request.method, template):
        raise OctopError(
            ErrorCode.FORBIDDEN,
            "read-only SEO access",
            details={"seo_access": "read_only"},
        )
    project_id = request.path_params.get("project_id")
    if project_id is not None:
        await service.assert_read_only_project(user, str(project_id))
