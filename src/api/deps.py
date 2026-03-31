from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Header

from core.exceptions import UnauthorizedError


def require_bearer_auth(
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> None:
    """Very small auth gate.

    OpenAPI declares bearerAuth; real JWT validation is out of scope here.
    This enforces presence of an Authorization: Bearer <token> header.
    """

    if not authorization:
        raise UnauthorizedError("Missing Authorization header")
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise UnauthorizedError("Invalid bearer token")


def resolve_tenant_id(
    tenant_id: str | None,
    x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-Id")] = None,
) -> str:
    return (tenant_id or x_tenant_id or "default").strip()


def tenant_id_dep(
    tenantId: str | None = None,
    x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-Id")] = None,
) -> str:
    return resolve_tenant_id(tenantId, x_tenant_id)


BearerAuthDep = Depends(require_bearer_auth)
TenantIdDep = Depends(tenant_id_dep)
