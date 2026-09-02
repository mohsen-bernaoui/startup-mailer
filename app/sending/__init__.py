"""Everything on the outbound side: templates, SMTP, pacing policy, the worker."""

from app.sending.policy import should_auto_pause
from app.sending.scheduler import Worker

__all__ = ["Worker", "should_auto_pause"]
