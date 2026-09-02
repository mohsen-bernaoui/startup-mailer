"""Email extraction: read heterogeneous source files, find address candidates in
their raw text, and repair the concatenation damage that PDF extraction causes."""

from app.extract.candidate import Candidate, Quality
from app.extract.matcher import find_candidates

__all__ = ["Candidate", "Quality", "find_candidates"]
