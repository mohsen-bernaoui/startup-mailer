"""Everything on the outbound side: templates, SMTP, pacing policy, the worker."""

from app.sending.policy import Suppression, should_auto_pause
from app.sending.scheduler import Worker

__all__ = ["Suppression", "Worker", "should_auto_pause"]
