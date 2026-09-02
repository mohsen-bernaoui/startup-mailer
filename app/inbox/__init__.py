"""Reading the mailbox back: bounces and replies.

Sending blind is what turns a job hunt into spam.  These scanners close the loop
- a dead address stops being retried, and a company that answered stops being
chased.
"""

from app.inbox.bounces import scan_bounces
from app.inbox.replies import scan_replies

__all__ = ["scan_bounces", "scan_replies"]
