"""HTTP surface.  Route handlers stay thin - the logic lives in
``app.campaigns``, ``app.sending`` and ``app.extract`` so the CLI behaves
identically."""

from fastapi import APIRouter

from app.api import (
    routes_blocklist,
    routes_campaigns,
    routes_health,
    routes_inbox,
    routes_queue,
    routes_recipients,
    routes_sources,
    routes_stats,
    routes_templates,
)

#: Versioned from the start of having more than one possible consumer.
#:
#: Every route is reachable at both ``/api/v1/...`` and the original
#: ``/api/...``. The unversioned prefix is kept because the shipped UI, the
#: Docker healthcheck and anything already bookmarked use it; new callers should
#: use ``/api/v1`` so a future breaking change has somewhere to go.
API_VERSION = "v1"

api_router = APIRouter(prefix="/api")
api_router.include_router(routes_health.router)
api_router.include_router(routes_sources.router)
api_router.include_router(routes_recipients.router)
api_router.include_router(routes_campaigns.router)
api_router.include_router(routes_queue.router)
api_router.include_router(routes_templates.router)
api_router.include_router(routes_blocklist.router)
api_router.include_router(routes_inbox.router)
api_router.include_router(routes_stats.router)


# The same routers mounted a second time under the versioned prefix. Built by
# re-including them rather than by re-declaring anything, so the two prefixes
# cannot drift apart.
versioned_router = APIRouter(prefix=f"/api/{API_VERSION}")
for _sub in (
    routes_health.router,
    routes_sources.router,
    routes_recipients.router,
    routes_campaigns.router,
    routes_queue.router,
    routes_templates.router,
    routes_blocklist.router,
    routes_inbox.router,
    routes_stats.router,
):
    versioned_router.include_router(_sub)

__all__ = ["API_VERSION", "api_router", "versioned_router"]
