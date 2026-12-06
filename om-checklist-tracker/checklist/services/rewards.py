import calendar
from datetime import date

from django.utils import timezone

from checklist.models import ChecklistTemplate, GlobalSettings, MonthlyRewardRecord, Submission
from dgpr.models import DgprDailyRecord, DgprInverter


def _display_user_name(user):
    if not user:
        return ""
    return (user.get_full_name() or user.username or "").strip()


def _to_local(dt):
    if dt is None or timezone.is_naive(dt):
        return dt
    return dt.astimezone(timezone.get_current_timezone())


def evaluate_site_monthly_rewards(site, year, month, *, settings_obj=None, today=None):
    """
    Evaluate a single site's monthly points, on-time checklist & DGPR stats,
    'Filled by' operator attribution, multi-tier reward eligibility, and dispatch status.

    Rule: ONLY on-time submissions filed on the target date at or before GlobalSettings.deadline
    earn points; missed-date backfills or late edits earn 0 points.
    """
    if settings_obj is None:
        settings_obj = GlobalSettings.get_solo()
    if today is None:
        today = timezone.localdate()

    days_in_month = calendar.monthrange(year, month)[1]
    month_start = date(year, month, 1)
    month_end = date(year, month, days_in_month)
    cutoff = settings_obj.deadline

    assigned = list(
        site.checklists.filter(active=True, template__active=True)
        .select_related("template")
        .order_by("position", "template__name")
    )
    req_templates = [sc.template for sc in assigned]
    if not req_templates:
        fallback = ChecklistTemplate.objects.filter(active=True).order_by("-version").first()
        if fallback:
            req_templates = [fallback]
    req_ids = {t.pk for t in req_templates}
    has_dgpr = DgprInverter.objects.filter(site=site, is_active=True).exists()

    subs_qs = (
        Submission.objects.filter(site=site, checklist_date__range=[month_start, month_end])
        .select_related("submitted_by", "template")
        .order_by("checklist_date", "submitted_at")
    )
    subs_by_day = {}
    for sub in subs_qs:
        subs_by_day.setdefault(sub.checklist_date, []).append(sub)

    dgpr_by_day = {}
    if has_dgpr:
        for rec in DgprDailyRecord.objects.filter(site=site, date__range=[month_start, month_end]).select_related("updated_by"):
            dgpr_by_day[rec.date] = rec

    daily_rows = []
    daily_points_by_date = {}
    total_points = 0
    checklist_points_total = 0
    dgpr_points_total = 0
    bonus_points_total = 0
    on_time_checklist_days = 0
    on_time_dgpr_days = 0
    late_backfill_days = 0
    completed_on_time_days = 0
    elapsed_days = 0
    filled_by_map = {}

    def _note_person(person_name, day_d, pts_added=0):
        clean = (person_name or "").strip()
        if not clean:
            return
        bucket = filled_by_map.setdefault(clean, {"name": clean, "entries": 0, "days": set(), "points": 0})
        bucket["entries"] += 1
        bucket["days"].add(day_d)
        bucket["points"] += pts_added

    for day_num in range(1, days_in_month + 1):
        d = date(year, month, day_num)
        if d > today:
            continue
        elapsed_days += 1

        day_subs = subs_by_day.get(d, [])
        req_subs_by_tid = {s.template_id: s for s in day_subs if s.template_id in req_ids}
        cl_complete = bool(req_ids) and len(req_subs_by_tid) >= len(req_ids)

        cl_on_time = False
        if cl_complete:
            cl_on_time = all(
                s.is_on_time
                and _to_local(s.submitted_at).date() == d
                and _to_local(s.submitted_at).time().replace(tzinfo=None) <= cutoff
                for s in req_subs_by_tid.values()
            )
        cl_late = bool(day_subs) and not cl_on_time

        dg_rec = dgpr_by_day.get(d) if has_dgpr else None
        dg_filed = dg_rec is not None
        dg_on_time = False
        if dg_rec is not None:
            if dg_rec.is_on_time:
                dg_on_time = True
            elif dg_rec.filed_at is None:
                upd_local = _to_local(dg_rec.updated_at)
                dg_on_time = (upd_local.date() == d and upd_local.time().replace(tzinfo=None) <= cutoff)
        dg_late = dg_filed and not dg_on_time

        if cl_on_time:
            on_time_checklist_days += 1
        if dg_on_time:
            on_time_dgpr_days += 1
        if cl_late or dg_late:
            late_backfill_days += 1

        if has_dgpr:
            c_pts = settings_obj.checklist_daily_points if cl_on_time else 0
            d_pts = settings_obj.dgpr_daily_points if dg_on_time else 0
            b_pts = settings_obj.combo_daily_bonus if (cl_on_time and dg_on_time) else 0
            if cl_on_time and dg_on_time:
                completed_on_time_days += 1
        else:
            c_pts = settings_obj.checklist_only_daily_points if cl_on_time else 0
            d_pts = 0
            b_pts = 0
            if cl_on_time:
                completed_on_time_days += 1

        day_pts = c_pts + d_pts + b_pts
        total_points += day_pts
        checklist_points_total += c_pts
        dgpr_points_total += d_pts
        bonus_points_total += b_pts

        day_fillers = []
        seen_day_fillers = set()
        for s in day_subs:
            nm = (s.signer_name or _display_user_name(s.submitted_by)).strip()
            if nm and nm not in seen_day_fillers:
                seen_day_fillers.add(nm)
                day_fillers.append(nm)
            _note_person(nm, d, 0)
        if dg_rec is not None:
            dg_nm = (dg_rec.filled_by or _display_user_name(dg_rec.updated_by)).strip()
            if dg_nm and dg_nm not in seen_day_fillers:
                seen_day_fillers.add(dg_nm)
                day_fillers.append(dg_nm)
            _note_person(dg_nm, d, 0)

        # Attribute day's points proportionally/cleanly to whoever filled entries that day
        if day_pts > 0 and day_fillers:
            per_filler = day_pts if len(day_fillers) == 1 else round(day_pts / len(day_fillers), 1)
            for fn in day_fillers:
                if fn in filled_by_map:
                    filled_by_map[fn]["points"] += per_filler

        daily_points_by_date[d.strftime("%Y-%m-%d")] = {
            "points": day_pts,
            "cl_on_time": cl_on_time,
            "dg_on_time": dg_on_time,
            "has_late": cl_late or dg_late,
        }

        if day_subs or dg_filed:
            daily_rows.append({
                "date": d,
                "checklist_submitted": len(req_subs_by_tid),
                "checklist_required": len(req_ids),
                "cl_on_time": cl_on_time,
                "cl_late": cl_late,
                "dgpr_filed": dg_filed,
                "dg_on_time": dg_on_time,
                "dg_late": dg_late,
                "points": day_pts,
                "checklist_points": c_pts,
                "dgpr_points": d_pts,
                "bonus_points": b_pts,
                "filled_by_names": day_fillers,
            })

    daily_rows.reverse()

    filled_by_breakdown = sorted(
        [
            {
                "name": info["name"],
                "entries": info["entries"],
                "days_count": len(info["days"]),
                "points": int(info["points"]) if float(info["points"]).is_integer() else round(info["points"], 1),
            }
            for info in filled_by_map.values()
        ],
        key=lambda x: (-x["days_count"], -x["entries"], x["name"].lower()),
    )

    required_points = settings_obj.silver_points or 0
    reward_name = (settings_obj.silver_reward_name or "").strip() or "Monthly O&M Reward"
    eligible = bool(settings_obj.reward_enabled and required_points > 0 and total_points >= required_points)
    achieved_reward = reward_name if eligible else ""
    points_remaining = max(0, required_points - total_points) if required_points > 0 else 0
    progress_pct = min(100, int(round((total_points / required_points) * 100))) if required_points > 0 else 0

    max_daily_points = (
        (settings_obj.checklist_daily_points + settings_obj.dgpr_daily_points + settings_obj.combo_daily_bonus)
        if has_dgpr
        else settings_obj.checklist_only_daily_points
    )
    record = MonthlyRewardRecord.objects.filter(site=site, year=year, month=month).select_related("marked_by").first()

    return {
        "site": site,
        "year": year,
        "month": month,
        "month_str": f"{year:04d}-{month:02d}",
        "month_label": month_start.strftime("%B %Y"),
        "has_dgpr": has_dgpr,
        "reward_enabled": settings_obj.reward_enabled,
        "max_daily_points": max_daily_points,
        "elapsed_days": elapsed_days,
        "days_in_month": days_in_month,
        "max_month_points": max_daily_points * days_in_month,
        "total_points": total_points,
        "checklist_points_total": checklist_points_total,
        "dgpr_points_total": dgpr_points_total,
        "bonus_points_total": bonus_points_total,
        "on_time_checklist_days": on_time_checklist_days,
        "on_time_dgpr_days": on_time_dgpr_days,
        "completed_on_time_days": completed_on_time_days,
        "late_backfill_days": late_backfill_days,
        "eligible": eligible,
        "reward_name": reward_name,
        "required_points": required_points,
        "points_remaining": points_remaining,
        "achieved_reward": achieved_reward,
        "progress_pct": progress_pct,
        "filled_by_breakdown": filled_by_breakdown,
        "daily_rows": daily_rows,
        "daily_points_by_date": daily_points_by_date,
        "reward_record": record,
        "reward_given": bool(record and record.reward_given),
    }


def evaluate_user_reward_history(site, current_year, current_month, *, months_back=5, settings_obj=None, today=None):
    """Return monthly reward summaries for recent past months (latest first)."""
    if settings_obj is None:
        settings_obj = GlobalSettings.get_solo()
    if today is None:
        today = timezone.localdate()

    history = []
    y, m = current_year, current_month
    for _ in range(months_back):
        m -= 1
        if m == 0:
            m = 12
            y -= 1
        summary = evaluate_site_monthly_rewards(site, y, m, settings_obj=settings_obj, today=today)
        if summary["daily_rows"] or summary["reward_given"]:
            history.append(summary)
    return history
