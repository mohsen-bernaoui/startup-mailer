"""Campaigns: who gets mailed, from which file, how many a day, and when."""

from app.campaigns.schedule import SchedulePlan, ScheduleRequest, plan_schedule
from app.campaigns.selection import SelectionSummary, resolve_selection, summarise_selection

__all__ = [
    "SchedulePlan",
    "ScheduleRequest",
    "SelectionSummary",
    "plan_schedule",
    "resolve_selection",
    "summarise_selection",
]
