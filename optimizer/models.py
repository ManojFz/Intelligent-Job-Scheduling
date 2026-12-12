"""Data models for the route optimization system."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

# Canonical labels: WO Priority 1 (highest) … WO Priority 7 (lowest)
WO_PRIORITY_LABELS: tuple[str, ...] = tuple(f"WO Priority {i}" for i in range(1, 8))

_WO_PRIORITY_RE = re.compile(r"(?i)(?:wo\s+)?priority\s*([1-7])")
_P_CODE_RE = re.compile(r"(?i)^p\s*([1-7])$")
_BARE_NUM_RE = re.compile(r"^([1-7])$")


def normalize_skill_list(raw: Any) -> list[str]:
    """Accept list or comma-separated string; always return trimmed skill tokens."""
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(s).strip() for s in raw if s is not None and str(s).strip()]
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if "," in text:
            return [part.strip() for part in text.split(",") if part.strip()]
        return [text]
    return []


def normalize_wo_priority(raw: Any) -> str:
    """Normalize ticket priority to ``WO Priority N`` (N=1..7).

    Accepts ``WO Priority 1``, ``wo priority 2``, ``Priority 3``, ``P4``, ``5``.
    Unknown / blank → ``WO Priority 7`` (lowest precedence).
    """
    if raw is None:
        return "WO Priority 7"
    text = str(raw).strip()
    if not text:
        return "WO Priority 7"
    m = _WO_PRIORITY_RE.search(text)
    if m:
        return f"WO Priority {m.group(1)}"
    m = _P_CODE_RE.match(text)
    if m:
        return f"WO Priority {m.group(1)}"
    m = _BARE_NUM_RE.match(text)
    if m:
        return f"WO Priority {m.group(1)}"
    return "WO Priority 7"


def priority_rank(priority: Any) -> int:
    """Lower rank = higher precedence. WO Priority 1 → 0 … WO Priority 7 → 6."""
    label = normalize_wo_priority(priority)
    try:
        return int(label.rsplit(" ", 1)[-1]) - 1
    except (TypeError, ValueError):
        return 6


def is_highest_priority(priority: Any) -> bool:
    """True for WO Priority 1 (highest precedence)."""
    return normalize_wo_priority(priority) == "WO Priority 1"


# ---------------------------------------------------------------------------
# Constraint configuration
# ---------------------------------------------------------------------------


@dataclass
class ConstraintRule:
    """A single constraint with status and enforcement type."""
    status: str = "Enabled"   # "Enabled" | "Disabled"
    type: str = "Hard"        # "Hard" | "Soft"

    @property
    def enabled(self) -> bool:
        return self.status.lower() == "enabled"

    @property
    def is_hard(self) -> bool:
        return self.enabled and self.type.lower() == "hard"

    @property
    def is_soft(self) -> bool:
        return self.enabled and self.type.lower() == "soft"

    @classmethod
    def from_dict(cls, d: dict) -> "ConstraintRule":
        return cls(status=d.get("status", "Enabled"), type=d.get("type", "Hard"))


def _rule(d: dict, key: str, default_status: str = "Enabled", default_type: str = "Hard") -> ConstraintRule:
    return ConstraintRule.from_dict(d[key]) if key in d else ConstraintRule(default_status, default_type)


@dataclass
class ConstraintConfig:
    """Runtime constraint settings parsed from the payload ``config`` block.

    Defaults replicate the original hardcoded behaviour so that payloads
    without a ``config`` key continue to work unchanged.
    """
    # Assignment eligibility constraints
    skill_match:             ConstraintRule = field(default_factory=lambda: ConstraintRule("Enabled", "Hard"))
    workflow:                ConstraintRule = field(default_factory=lambda: ConstraintRule("Enabled", "Hard"))
    worklocation:            ConstraintRule = field(default_factory=lambda: ConstraintRule("Enabled", "Soft"))
    # Capacity / scheduling constraints
    max_ticket_per_day:      ConstraintRule = field(default_factory=lambda: ConstraintRule("Enabled", "Hard"))
    overtime:                ConstraintRule = field(default_factory=lambda: ConstraintRule("Enabled", "Soft"))
    sla:                     ConstraintRule = field(default_factory=lambda: ConstraintRule("Enabled", "Hard"))
    priority:                ConstraintRule = field(default_factory=lambda: ConstraintRule("Enabled", "Hard"))
    # Soft cost-shaping constraints
    rating:                  ConstraintRule = field(default_factory=lambda: ConstraintRule("Enabled", "Soft"))
    engineer_base_location:  ConstraintRule = field(default_factory=lambda: ConstraintRule("Enabled", "Soft"))
    engineer_end_location:   ConstraintRule = field(default_factory=lambda: ConstraintRule("Disabled", "Soft"))

    @classmethod
    def from_dict(cls, d: dict) -> "ConstraintConfig":
        return cls(
            skill_match=_rule(d, "skill_match"),
            workflow=_rule(d, "workflow"),
            worklocation=_rule(d, "worklocation", "Enabled", "Soft"),
            max_ticket_per_day=_rule(d, "max_ticket_per_day"),
            overtime=_rule(d, "overtime", "Enabled", "Soft"),
            sla=_rule(d, "sla"),
            priority=_rule(d, "priority"),
            rating=_rule(d, "rating", "Enabled", "Soft"),
            engineer_base_location=_rule(d, "engineer_base_location", "Enabled", "Soft"),
            engineer_end_location=_rule(d, "engineer_end_location", "Disabled", "Soft"),
        )

    @classmethod
    def default(cls) -> "ConstraintConfig":
        return cls()


@dataclass
class SolverParams:
    """Tunable parameters from payload root (optional)."""

    travel_speed_kmph: float = 30.0
    cluster_radius_km: float = 15.0
    preferred_override_gap: float = 50.0

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "SolverParams":
        return cls(
            travel_speed_kmph=float(payload.get("travel_speed_kmph", 30)),
            cluster_radius_km=float(payload.get("cluster_radius_km", 15)),
            preferred_override_gap=float(payload.get("preferred_override_gap", 50)),
        )


# ---------------------------------------------------------------------------
# Domain models
# ---------------------------------------------------------------------------


@dataclass
class Location:
    lat: float
    lng: float

    def to_tuple(self) -> tuple[float, float]:
        return (self.lat, self.lng)

    def to_api_string(self) -> str:
        return f"{self.lat},{self.lng}"


@dataclass
class BreakWindow:
    start: str  # "13:00"
    end: str    # "13:30"


@dataclass
class Engineer:
    engineer_id: str
    base_location: Location
    shift_start: str
    shift_end: str
    break_window: BreakWindow
    overtime_allowed: bool
    skills: list[str]
    skill_ratings: dict[str, int]
    max_jobs_per_shift: int
    workflows: list[str]  # e.g. ["Breakfix", "Installation"]; empty = all
    locations: list[str]   # area names e.g. ["Hebbal", "ECity", "HSR"]; empty = all
    available_slots: list[str] = None  # e.g. ["08-10", "11-13", "14-16"]
    slot_based: bool = False

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Engineer":
        bl = d.get("base_location") or {}
        if not isinstance(bl, dict):
            bl = {}
        bw = d.get("break_window") or {"start": "13:00", "end": "13:30"}
        if not isinstance(bw, dict):
            bw = {"start": "13:00", "end": "13:30"}
        max_from_shift = int(d.get("max_jobs_per_shift", 8) or 8)

        raw_slots = d.get("availableSlots") or d.get("available_slots") or d.get("slots")
        if isinstance(raw_slots, list):
            slot_count = len(raw_slots)
            available_slots = raw_slots
        elif raw_slots is not None:
            slot_count = int(raw_slots)
            available_slots = None
        else:
            slot_count = None
            available_slots = None

        effective_max = min(slot_count, max_from_shift) if slot_count is not None else max_from_shift

        return cls(
            engineer_id=d["engineer_id"],
            base_location=Location(
                lat=float(bl.get("lat") or 0.0),
                lng=float(bl.get("lng") or 0.0),
            ),
            shift_start=d.get("shift_start", "09:00"),
            shift_end=d.get("shift_end", "18:00"),
            break_window=BreakWindow(
                start=(bw.get("start") or "13:00"),
                end=(bw.get("end") or "13:30"),
            ),
            overtime_allowed=d.get("overtime_allowed", False),
            skills=normalize_skill_list(d.get("skills")),
            skill_ratings=d.get("skill_ratings", {}) or {},
            max_jobs_per_shift=effective_max,
            workflows=d.get("workflows", []) or [],
            locations=d.get("locations", []) or d.get("areas", []) or [],
            available_slots=available_slots,
            slot_based=raw_slots is not None,
        )


@dataclass
class Job:
    job_id: str
    location: Location
    required_skills: list[str]
    priority: str  # WO Priority 1 (highest) … WO Priority 7 (lowest)
    sla_deadline: Optional[str]  # ISO datetime; None means no SLA deadline
    estimated_duration_min: int
    workflow_type: str
    preferred_engineer_id: Optional[str] = None
    location_name: Optional[str] = None  # area e.g. "Hebbal", "ECity", "HSR"
    customer_address: Optional[str] = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Job":
        loc = d.get("location") or {}
        if not isinstance(loc, dict):
            loc = {}
        return cls(
            job_id=d["job_id"],
            location=Location(
                lat=float(loc.get("lat") or 0.0),
                lng=float(loc.get("lng") or 0.0),
            ),
            required_skills=normalize_skill_list(d.get("required_skills")),
            priority=normalize_wo_priority(d.get("priority")),
            sla_deadline=d.get("sla_deadline") or None,
            estimated_duration_min=int(d.get("estimated_duration_min", 60) or 60),
            workflow_type=d.get("workflow_type", "Breakfix") or "Breakfix",
            preferred_engineer_id=d.get("preferred_engineer_id"),
            location_name=d.get("location_name") or d.get("area"),
            customer_address=d.get("customer_address") or d.get("address"),
        )


@dataclass
class RouteStop:
    stop: int
    job_id: str
    location: Location
    travel_from_prev_min: float
    travel_from_prev_km: float
    arrival_time: str
    start_time: str
    end_time: str
    sla_deadline: Optional[str]
    sla_slack_min: float
    sla_met: bool
    priority: str
    workflow_type: str
    estimated_duration_min: int = 0
    location_name: Optional[str] = None
    slot_index: Optional[int] = None
    slot_label: Optional[str] = None


@dataclass
class EngineerRoute:
    engineer_id: str
    cluster_id: str
    start_location: Location
    shift_start: str
    shift_end: str
    utilization_pct: float
    total_travel_km: float
    total_travel_min: float
    overtime_min: int
    route: list[RouteStop]
    break_slot: dict  # {"start": "13:00", "end": "13:30"}


@dataclass
class UnassignedJob:
    job_id: str
    reason: str


@dataclass
class SolveSummary:
    total_jobs: int
    assigned_jobs: int
    unassigned_jobs: int
    sla_met: int
    sla_at_risk: int
    total_travel_km: float
    avg_utilization_pct: float


@dataclass
class OptimizerOutput:
    solve_date: str
    solve_time_ms: float
    summary: SolveSummary
    engineer_routes: list[EngineerRoute]
    unassigned: list[UnassignedJob]
    assignment_audit: list[dict[str, Any]] = field(default_factory=list)
    engineer_assignment_timelines: list[dict[str, Any]] = field(default_factory=list)

    @staticmethod
    def _stop_dict(s: "RouteStop") -> dict[str, Any]:
        if s.slot_index is not None:
            return {
                "slot": int(s.slot_index),
                "slot_label": s.slot_label or "",
                "job_id": s.job_id,
                "location": {"lat": float(s.location.lat), "lng": float(s.location.lng)},
                "travel_from_prev_km": float(round(s.travel_from_prev_km, 1)),
                "sla_deadline": s.sla_deadline,
                "sla_met": bool(s.sla_met),
                "priority": s.priority,
                "workflow_type": s.workflow_type,
                "location_name": s.location_name,
            }
        return {
            "stop": int(s.stop),
            "job_id": s.job_id,
            "location": {"lat": float(s.location.lat), "lng": float(s.location.lng)},
            "travel_from_prev_min": int(round(s.travel_from_prev_min)),
            "travel_from_prev_km": float(round(s.travel_from_prev_km, 1)),
            "arrival_time": s.arrival_time,
            "start_time": s.start_time,
            "end_time": s.end_time,
            "sla_deadline": s.sla_deadline,
            "sla_slack_min": int(round(s.sla_slack_min)),
            "sla_met": bool(s.sla_met),
            "priority": s.priority,
            "workflow_type": s.workflow_type,
            "estimated_duration_min": int(s.estimated_duration_min),
            "location_name": s.location_name,
        }

    def _engineer_route_dict(self, r: "EngineerRoute") -> dict[str, Any]:
        d = {
            "engineer_id": r.engineer_id,
            "cluster_id": r.cluster_id,
            "start_location": {"lat": float(r.start_location.lat), "lng": float(r.start_location.lng)},
            "shift_start": r.shift_start,
            "shift_end": r.shift_end,
            "utilization_pct": float(round(r.utilization_pct, 1)),
            "total_travel_km": float(round(r.total_travel_km, 1)),
            "total_travel_min": int(round(r.total_travel_min)),
            "overtime_min": int(r.overtime_min),
            "route": [self._stop_dict(s) for s in r.route],
        }
        if r.break_slot:
            d["break"] = r.break_slot
        return d

    def to_dict(self) -> dict[str, Any]:
        return {
            "solve_date": str(self.solve_date),
            "solve_time_ms": float(self.solve_time_ms),
            "summary": {
                "total_jobs": int(self.summary.total_jobs),
                "assigned_jobs": int(self.summary.assigned_jobs),
                "unassigned_jobs": int(self.summary.unassigned_jobs),
                "sla_met": int(self.summary.sla_met),
                "sla_at_risk": int(self.summary.sla_at_risk),
                "total_travel_km": float(round(self.summary.total_travel_km, 1)),
                "avg_utilization_pct": float(round(self.summary.avg_utilization_pct, 1)),
            },
            "engineer_routes": [
                self._engineer_route_dict(r)
                for r in self.engineer_routes
            ],
            "unassigned": [{"job_id": u.job_id, "reason": u.reason} for u in self.unassigned],
            "assignment_audit": self.assignment_audit,
            "engineer_assignment_timelines": self.engineer_assignment_timelines,
        }
