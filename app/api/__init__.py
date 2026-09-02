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

__all__ = ["api_router"]
