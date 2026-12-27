"""HTTP routes for vault pages. Mounted only when ARCHIVUM_VAULT_AUDIENCES names an audience."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from . import vault, vault_export


class PageUpsert(BaseModel):
    path: str
    text: str  # its length is checked by the store: a validation error here would echo the text
    revision: str = Field(min_length=1, max_length=100)
    attribution: str | None = Field(default=None, max_length=200)
    committed_at: str | None = Field(default=None, max_length=40)


class PageSync(BaseModel):
    namespace: str
    revision: str = Field(min_length=1, max_length=100)
    base: str | None = None
    upserts: list[PageUpsert] = Field(default_factory=list, max_length=vault.SYNC_PAGES)
    deletes: list[str] = Field(default_factory=list, max_length=vault.SYNC_PAGES)


def vault_routes(memory, identify, reader, audiences, records):
    """`identify` resolves any live credential; `reader` is one allowed to read memory."""
    router = APIRouter()

    def enabled(principal):
        if vault.audience(principal["scope_id"]) not in audiences:
            raise HTTPException(status_code=404, detail="Vault pages are not enabled")
        return principal

    def page_reader(principal=Depends(reader)):
        if "pages" not in enabled(principal)["permissions"]:
            raise HTTPException(status_code=403, detail="This token is not approved for vault pages; the owner can approve it under Agents")
        return principal

    def sync_client(principal=Depends(identify)):
        found = vault.sync_principal(memory, principal)
        if not found:
            raise HTTPException(status_code=403, detail="Vault sync credential required")
        return enabled(found)

    @router.get("/v1/vault/manifest")
    def manifest(principal=Depends(sync_client)):
        return vault.manifest(memory, principal)

    @router.post("/v1/vault/sync")
    def sync(payload: PageSync, principal=Depends(sync_client)):
        # The credential decides where pages go. The name only catches a sync run from the wrong checkout.
        if payload.namespace != principal["namespace"]:
            raise HTTPException(status_code=403, detail="This credential belongs to another vault")
        try:
            return vault.sync(memory, principal, payload.revision, payload.base, [page.model_dump() for page in payload.upserts], payload.deletes)
        except vault.VaultConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @router.get("/v1/pages")
    def pages(q: str = "", limit: int = 10, project: str = "", principal=Depends(page_reader)):
        return vault.search(memory, q, principal["scope_id"], limit=limit, project=project or None)

    @router.get("/v1/vault/export")
    def export(principal=Depends(reader)):
        if enabled(principal)["scope_id"] != vault_export.SCOPE:
            raise HTTPException(status_code=403, detail="Only company memory can be exported")
        if "sessions" not in principal["permissions"]:
            raise HTTPException(status_code=403, detail="The export includes problem and fix records, so this token needs the sessions permission")
        return {"files": vault_export.export(memory, records), "namespaces": vault.namespaces(memory, vault_export.SCOPE)}

    return router
