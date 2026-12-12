"""Build per-ticket assignment audit and per-engineer assignment timelines."""

from __future__ import annotations

from typing import Any, Optional

import numpy as np

from optimizer.clustering import (
    _can_add_job,
    _compute_spread_km,
    _dist_base_to_job_km,
    _engineer_has_all_skills,
    _engineer_matches_location,
    _engineer_matches_workflow,
    _spread_to_dynamic_limit,
    _total_score_for_assignment,
    _travel_leg_km,
    is_hard_eligible,
)
from optimizer.config import SPREAD_ENABLED
from optimizer.models import ConstraintConfig, Engineer, Job, SolverParams
from optimizer.scoring import compute_soft_score
from optimizer.time_utils import passes_shift_and_sla_after_travel, travel_time_minutes_spec


def _capacity_label(eng: Engineer, used: int) -> str:
    slots = eng.available_slots or []
    if eng.slot_based and slots:
        return f"{used}/{len(slots)} slots ({used}/{eng.max_jobs_per_shift} jobs)"
    return f"{used}/{eng.max_jobs_per_shift} jobs"


def _effective_capacity(eng: Engineer) -> int:
    slots = eng.available_slots or []
    slot_cap = len(slots) if eng.slot_based and slots else eng.max_jobs_per_shift
    return min(eng.max_jobs_per_shift, slot_cap) if slot_cap else eng.max_jobs_per_shift


def _missing_skills(eng: Engineer, job: Job) -> list[str]:
    return [s for s in (job.required_skills or []) if s not in (eng.skills or [])]


def _jobs_before_assignment(
    eng: Engineer,
    job: Job,
    engineer_jobs: dict[str, list[Job]],
) -> list[Job]:
    """Route state immediately before *job* was placed on *eng*."""
    route = engineer_jobs.get(eng.engineer_id, [])
    if job not in route:
        return list(route)
    idx = route.index(job)
    return list(route[:idx])


def _jobs_at_assignment_round(
    eng: Engineer,
    winner: Engineer,
    job: Job,
    engineer_jobs: dict[str, list[Job]],
) -> list[Job]:
    """Approximate engineer route when *job* was assigned to *winner* (round-robin step)."""
    if eng.engineer_id == winner.engineer_id:
        return _jobs_before_assignment(winner, job, engineer_jobs)

    winner_route = engineer_jobs.get(winner.engineer_id, [])
    if job not in winner_route:
        eng_route = engineer_jobs.get(eng.engineer_id, [])
        return list(eng_route)

    winner_idx = winner_route.index(job)
    eng_route = engineer_jobs.get(eng.engineer_id, [])
    return list(eng_route[: min(len(eng_route), winner_idx)])


def _previous_job_label(current_before: list[Job]) -> str:
    if not current_before:
        return "base location"
    return current_before[-1].job_id


def _winner_assignment_reason(
    eng: Engineer,
    job: Job,
    current_before: list[Job],
    leg_km: float,
    leg_min: float,
    total_score: float,
    capacity: str,
) -> str:
    prev = _previous_job_label(current_before)
    if not current_before:
        return (
            f"Assigned — nearest eligible job from {prev} ({leg_km:.1f} km, ~{leg_min:.0f} min). "
            f"Score {total_score:.2f} (lowest among eligible engineers). Capacity {capacity}."
        )
    return (
        f"Assigned — nearest from previous job {prev} ({leg_km:.1f} km, ~{leg_min:.0f} min). "
        f"Score {total_score:.2f} (lowest among eligible engineers). Capacity {capacity}."
    )


def _evaluate_engineer(
    eng: Engineer,
    job: Job,
    engineer_jobs: dict[str, list[Job]],
    assigned_engineer_id: Optional[str],
    winner_eng: Optional[Engineer],
    location_index: dict,
    travel_distance_meters: np.ndarray,
    travel_time_seconds: np.ndarray,
    cfg: Optional[ConstraintConfig],
    solve_date: str,
    break_duration_min: int,
    solver_params: SolverParams,
    winner_score: Optional[float],
) -> dict[str, Any]:
    req_skills = job.required_skills or []
    skill_label = ", ".join(req_skills) if req_skills else "(none)"
    workflow = job.workflow_type or "(none)"
    location = getattr(job, "location_name", None) or ""

    is_winner = assigned_engineer_id == eng.engineer_id
    if is_winner or winner_eng is None:
        current_before = _jobs_before_assignment(eng, job, engineer_jobs)
    else:
        current_before = _jobs_at_assignment_round(eng, winner_eng, job, engineer_jobs)

    used_before = len(current_before)
    cap = _effective_capacity(eng)
    capacity = _capacity_label(eng, used_before)
    previous_job_id = None if not current_before else current_before[-1].job_id

    ev: dict[str, Any] = {
        "engineer_id": eng.engineer_id,
        "eligible": False,
        "outcome": "rejected",
        "capacity": capacity,
        "previous_job_id": previous_job_id,
        "engineer_skills": list(eng.skills or []),
        "reason": "",
    }

    missing = _missing_skills(eng, job)
    if missing:
        ev["missing_skills"] = missing
        ev["reason"] = (
            f"Rejected — missing required skill(s): {', '.join(missing)}. "
            f"Engineer has: {', '.join(eng.skills) if eng.skills else '(none)'}."
        )
        return ev

    if not _engineer_matches_workflow(eng, workflow):
        ev["reason"] = (
            f"Rejected — workflow '{workflow}' not in engineer workflows "
            f"({', '.join(eng.workflows) if eng.workflows else 'none'})."
        )
        return ev

    if cfg is not None and cfg.worklocation.is_hard and location:
        if not _engineer_matches_location(eng, location):
            ev["reason"] = (
                f"Rejected — work location '{location}' not covered by engineer "
                f"({', '.join(eng.locations) if eng.locations else 'none'})."
            )
            return ev

    if not is_hard_eligible(eng, job, cfg):
        ev["reason"] = (
            f"Rejected — hard eligibility failed for skill(s) {skill_label}, "
            f"workflow {workflow}, location {location or '(any)'}."
        )
        return ev

    ev["eligible"] = True

    if used_before >= cap:
        ev["outcome"] = "rejected"
        ev["reason"] = f"Rejected — at full capacity at assignment time ({capacity})."
        return ev

    proposed = current_before + [job]
    if SPREAD_ENABLED:
        spread_km = _compute_spread_km(
            eng.engineer_id, proposed, location_index, travel_distance_meters,
        )
        spread_limit = _spread_to_dynamic_limit(spread_km)
        ev["route_spread_km"] = round(spread_km, 1)
        ev["route_spread_limit_km"] = spread_limit

        if len(proposed) > min(eng.max_jobs_per_shift, spread_limit):
            ev["outcome"] = "rejected"
            ev["reason"] = (
                f"Rejected — this job is too far from other jobs on the route "
                f"({spread_km:.1f} km spread). Too much travel to fit in the shift."
            )
            return ev

    if not _can_add_job(
        eng, current_before, job, location_index, travel_distance_meters,
        travel_time_seconds, cfg, solve_date, break_duration_min, solver_params,
    ):
        if solve_date:
            _ok, job_end, sla_limit, shift_cap = passes_shift_and_sla_after_travel(
                eng, job, current_before, location_index, travel_distance_meters,
                solve_date, break_duration_min, solver_params.travel_speed_kmph, cfg,
            )
            if job_end > shift_cap:
                ev["reason"] = (
                    "Rejected — job would end after shift/overtime window "
                    f"(estimated end {job_end:.0f} min vs limit {shift_cap:.0f} min)."
                )
            elif job_end > sla_limit:
                ev["reason"] = (
                    "Rejected — SLA deadline not met after travel and service time "
                    f"(estimated end {job_end:.0f} min vs SLA limit {sla_limit:.0f} min)."
                )
            else:
                ev["reason"] = "Rejected — schedule/slot/spread constraint not satisfied."
        else:
            ev["reason"] = "Rejected — operational constraint (spread/slot/capacity) not satisfied."
        ev["outcome"] = "rejected"
        return ev

    leg_km = _travel_leg_km(eng, current_before, job, location_index, travel_distance_meters)
    base_km = _dist_base_to_job_km(eng, job, location_index, travel_distance_meters)
    leg_min = travel_time_minutes_spec(leg_km, solver_params.travel_speed_kmph)
    cluster_ok = _engineer_matches_location(eng, location or None)
    base_for_score = base_km if base_km < 99998 else 0.0
    if cfg is not None and not cfg.engineer_base_location.enabled:
        base_for_score = 0.0

    soft_score = compute_soft_score(
        eng, job,
        travel_leg_km=leg_km,
        travel_leg_min=leg_min,
        dist_base_to_job_km=base_for_score,
        cluster_radius_km=solver_params.cluster_radius_km,
        cfg=cfg,
        cluster_coherent=cluster_ok,
    )
    total_score = _total_score_for_assignment(
        eng, job, current_before, location_index,
        travel_distance_meters, travel_time_seconds, cfg, solver_params,
    )

    ev["travel_from_prev_km"] = round(leg_km, 1)
    ev["travel_from_prev_min"] = round(leg_min, 1)
    ev["distance_from_base_km"] = round(base_km, 1) if base_km < 99998 else None
    ev["soft_score"] = round(soft_score, 2)
    ev["total_score"] = round(total_score, 2)

    if is_winner:
        ev["outcome"] = "assigned"
        ev["score_delta_vs_winner"] = 0.0
        ev["reason"] = _winner_assignment_reason(
            eng, job, current_before, leg_km, leg_min, total_score, capacity,
        )
        return ev

    if winner_score is not None:
        delta = round(total_score - winner_score, 2)
        ev["score_delta_vs_winner"] = delta
        ev["outcome"] = "not_chosen"
        prev = _previous_job_label(current_before)
        ev["reason"] = (
            f"Not chosen — eligible from {prev} ({leg_km:.1f} km, ~{leg_min:.0f} min) "
            f"with score {total_score:.2f} (+{delta:.2f} vs winner). "
            f"Another engineer had a better (lower) score for this ticket."
        )
    else:
        ev["outcome"] = "not_chosen"
        prev = _previous_job_label(current_before)
        ev["reason"] = (
            f"Not chosen — eligible from {prev} ({leg_km:.1f} km) but ticket remained unassigned. "
            f"Score {total_score:.2f}, capacity {capacity}."
        )
    return ev


def _build_narrative(
    job: Job,
    assigned_engineer_id: Optional[str],
    evaluations: list[dict[str, Any]],
    unassigned_summary: Optional[str],
) -> str:
    req = ", ".join(job.required_skills) if job.required_skills else "(none)"
    loc = getattr(job, "location_name", None) or "-"
    address = getattr(job, "customer_address", None) or "-"
    lines = [
        f"{job.job_id} — {job.workflow_type} | Skill: {req} | "
        f"Priority: {job.priority} | Location: {loc} | Address: {address}",
        "",
    ]

    if assigned_engineer_id:
        winner = next((e for e in evaluations if e["engineer_id"] == assigned_engineer_id), None)
        lines.append(f"Assigned to: {assigned_engineer_id}")
        if winner:
            lines.append(winner["reason"])
        lines.append("")
        lines.append("Other engineers:")
    else:
        lines.append("Assigned to: None (unassigned)")
        if unassigned_summary:
            lines.append(unassigned_summary)
        lines.append("")
        lines.append("Engineer evaluations:")

    for ev in evaluations:
        if assigned_engineer_id and ev["engineer_id"] == assigned_engineer_id:
            continue
        tag = {
            "assigned": "ASSIGNED",
            "not_chosen": "NOT CHOSEN",
            "rejected": "REJECTED",
        }.get(ev.get("outcome", "rejected"), "REJECTED")
        lines.append(f"  {ev['engineer_id']} [{tag}] — {ev['reason']}")

    return "\n".join(lines)


def build_assignment_audit(
    jobs: list[Job],
    engineers: list[Engineer],
    engineer_jobs: dict[str, list[Job]],
    unassigned_by_id: dict[str, str],
    location_index: dict,
    travel_distance_meters: np.ndarray,
    travel_time_seconds: np.ndarray,
    cfg: Optional[ConstraintConfig],
    solve_date: str,
    break_duration_min: int,
    solver_params: SolverParams,
) -> list[dict[str, Any]]:
    """Return assignment audit entries for every job."""
    eng_by_id = {e.engineer_id: e for e in engineers}
    job_to_engineer: dict[str, str] = {}
    for eng_id, route in engineer_jobs.items():
        for j in route:
            job_to_engineer[j.job_id] = eng_id

    audit: list[dict[str, Any]] = []

    for job in jobs:
        assigned_id = job_to_engineer.get(job.job_id)
        status = "assigned" if assigned_id else "unassigned"
        winner_eng = eng_by_id.get(assigned_id) if assigned_id else None

        preliminary: list[dict[str, Any]] = []
        for eng in engineers:
            preliminary.append(_evaluate_engineer(
                eng, job, engineer_jobs, assigned_id, winner_eng,
                location_index, travel_distance_meters, travel_time_seconds,
                cfg, solve_date, break_duration_min, solver_params,
                winner_score=None,
            ))

        winner_score: Optional[float] = None
        if assigned_id:
            winner_ev = next((e for e in preliminary if e["engineer_id"] == assigned_id), None)
            if winner_ev and winner_ev.get("total_score") is not None:
                winner_score = float(winner_ev["total_score"])

        evaluations: list[dict[str, Any]] = []
        for eng in engineers:
            ev = _evaluate_engineer(
                eng, job, engineer_jobs, assigned_id, winner_eng,
                location_index, travel_distance_meters, travel_time_seconds,
                cfg, solve_date, break_duration_min, solver_params,
                winner_score=winner_score,
            )
            evaluations.append(ev)

        eligible_count = sum(1 for e in evaluations if e.get("eligible"))
        winner_summary = ""
        if assigned_id and winner_score is not None:
            winner_ev = next((e for e in evaluations if e["engineer_id"] == assigned_id), None)
            if winner_ev:
                winner_summary = winner_ev["reason"]
            else:
                winner_summary = (
                    f"Assigned to {assigned_id} — score {winner_score:.2f} "
                    f"(best among {eligible_count} eligible engineer(s))"
                )
        elif not assigned_id:
            winner_summary = unassigned_by_id.get(job.job_id, "No engineer could take this ticket")

        narrative = _build_narrative(
            job, assigned_id, evaluations,
            unassigned_summary=winner_summary if not assigned_id else None,
        )

        audit.append({
            "job_id": job.job_id,
            "priority": job.priority,
            "workflow_type": job.workflow_type,
            "required_skills": list(job.required_skills or []),
            "location_name": getattr(job, "location_name", None) or "",
            "customer_address": getattr(job, "customer_address", None) or "",
            "assigned_engineer_id": assigned_id,
            "assignment_status": status,
            "winner_summary": winner_summary,
            "detail_narrative": narrative,
            "engineer_evaluations": evaluations,
        })

    return audit


def build_engineer_assignment_timelines(
    engineers: list[Engineer],
    engineer_jobs: dict[str, list[Job]],
    assignment_audit: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Per-engineer ordered list of assigned jobs with assignment reasons."""
    audit_by_job = {entry["job_id"]: entry for entry in assignment_audit}
    timelines: list[dict[str, Any]] = []

    for eng in engineers:
        route = engineer_jobs.get(eng.engineer_id, [])
        steps: list[dict[str, Any]] = []

        for seq, job in enumerate(route, start=1):
            entry = audit_by_job.get(job.job_id, {})
            evaluations = entry.get("engineer_evaluations") or []
            winner_ev = next(
                (e for e in evaluations if e.get("engineer_id") == eng.engineer_id),
                {},
            )
            prev_job_id = winner_ev.get("previous_job_id")
            travel_km = winner_ev.get("travel_from_prev_km")
            travel_min = winner_ev.get("travel_from_prev_min")
            reason = winner_ev.get("reason") or entry.get("winner_summary") or ""

            if not reason and travel_km is not None:
                prev_label = prev_job_id or "base location"
                reason = (
                    f"Assigned — {travel_km:.1f} km from {prev_label}"
                    + (f" (~{travel_min:.0f} min)" if travel_min is not None else "")
                )

            steps.append({
                "sequence": seq,
                "job_id": job.job_id,
                "priority": job.priority,
                "workflow_type": job.workflow_type,
                "location_name": getattr(job, "location_name", None) or entry.get("location_name") or "",
                "customer_address": getattr(job, "customer_address", None) or entry.get("customer_address") or "",
                "previous_job_id": prev_job_id,
                "travel_from_prev_km": travel_km,
                "travel_from_prev_min": travel_min,
                "total_score": winner_ev.get("total_score"),
                "capacity_at_assignment": winner_ev.get("capacity"),
                "reason": reason,
            })

        timelines.append({
            "engineer_id": eng.engineer_id,
            "total_assigned": len(steps),
            "assignments": steps,
        })

    return timelines
