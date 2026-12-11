import calendar
import math
from datetime import date

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from checklist.models import ChecklistTemplate, GlobalSettings, MonthlyRewardRecord, Site, SiteChecklist, SiteIncharge, Submission
from dgpr.models import DgprDailyRecord, DgprInverter

_UNSET = object()
_RANKINGS_VER_KEY = "om:rankings:ver"


def invalidate_rankings_cache():
    try:
        cache.incr(_RANKINGS_VER_KEY)
    except ValueError:
        cache.set(_RANKINGS_VER_KEY, 1, timeout=None)


def _display_user_name(user):
    if not user:
        return ""
    return (user.get_full_name() or user.username or "").strip()


def _to_local(dt):
    if dt is None or timezone.is_naive(dt):
        return dt
    return dt.astimezone(timezone.get_current_timezone())


def _resolve_site_req_ids(site, req_ids=_UNSET):
    if req_ids is not _UNSET:
        return set(req_ids)
    assigned_ids = list(
        SiteChecklist.objects.filter(site=site, active=True, template__active=True)
        .values_list("template_id", flat=True)
    )
    if not assigned_ids:
        fallback_id = (
            ChecklistTemplate.objects.filter(active=True)
            .order_by("-version")
            .values_list("id", flat=True)
            .first()
        )
        if fallback_id is not None:
            assigned_ids = [fallback_id]
    return set(assigned_ids)


def evaluate_site_monthly_rewards(
    site,
    year,
    month,
    *,
    settings_obj=None,
    today=None,
    req_ids=_UNSET,
    has_dgpr=_UNSET,
    subs_list=_UNSET,
    dgpr_list=_UNSET,
    reward_record=_UNSET,
):
    """
    Evaluate a site's checklist-wise monthly points & eligibility:
      • Each individual checklist submitted on-time before cutoff earns settings.points_per_checklist.
      • Each daily DGPR filed on-time before cutoff earns settings.points_per_dgpr.
      • Missed-date backfills or post-cutoff entries earn 0 points.
      • Tracks running MTD ratio (e.g. 11/11, 22/22, 32/33) AND monthly % target eligibility.
    """
    if settings_obj is None:
        settings_obj = GlobalSettings.get_solo()
    if today is None:
        today = timezone.localdate()

    days_in_month = calendar.monthrange(year, month)[1]
    month_start = date(year, month, 1)
    month_end = date(year, month, days_in_month)
    cutoff = settings_obj.deadline

    req_ids = _resolve_site_req_ids(site, req_ids)
    n_checklists = len(req_ids)
    if has_dgpr is _UNSET:
        has_dgpr = DgprInverter.objects.filter(site=site, is_active=True).exists()

    pts_per_cl = settings_obj.points_per_checklist
    pts_per_dgpr = settings_obj.points_per_dgpr if has_dgpr else 0
    max_daily_points = (n_checklists * pts_per_cl) + pts_per_dgpr

    if subs_list is _UNSET:
        subs_iter = (
            Submission.objects.filter(site=site, checklist_date__range=[month_start, month_end])
            .select_related("submitted_by")
            .order_by("checklist_date", "submitted_at")
        )
    else:
        subs_iter = subs_list
    subs_by_day = {}
    for sub in subs_iter:
        subs_by_day.setdefault(sub.checklist_date, []).append(sub)

    dgpr_by_day = {}
    if has_dgpr:
        if dgpr_list is _UNSET:
            dgpr_iter = DgprDailyRecord.objects.filter(
                site=site, date__range=[month_start, month_end]
            ).select_related("updated_by")
        else:
            dgpr_iter = dgpr_list
        for rec in dgpr_iter:
            dgpr_by_day[rec.date] = rec

    daily_rows = []
    daily_points_by_date = {}
    total_points = 0
    elapsed_possible_points = 0
    checklist_points_total = 0
    dgpr_points_total = 0
    on_time_checklist_count_total = 0
    on_time_checklist_days = 0
    on_time_dgpr_days = 0
    late_backfill_days = 0
    completed_on_time_days = 0
    elapsed_days = 0
    filled_by_map = {}

    def _note_person(person_name, day_d):
        clean = (person_name or "").strip()
        if not clean:
            return
        bucket = filled_by_map.setdefault(clean, {"name": clean, "entries": 0, "days": set(), "points": 0})
        bucket["entries"] += 1
        bucket["days"].add(day_d)

    for day_num in range(1, days_in_month + 1):
        d = date(year, month, day_num)
        if d > today:
            continue
        elapsed_days += 1
        elapsed_possible_points += max_daily_points

        day_subs = subs_by_day.get(d, [])
        req_subs_by_tid = {s.template_id: s for s in day_subs if s.template_id in req_ids}
        on_time_subs = [
            s
            for s in req_subs_by_tid.values()
            if s.is_on_time
            and _to_local(s.submitted_at).date() == d
            and _to_local(s.submitted_at).time().replace(tzinfo=None) <= cutoff
        ]
        on_time_cl_count = len(on_time_subs)
        on_time_checklist_count_total += on_time_cl_count
        cl_all_on_time = (n_checklists > 0 and on_time_cl_count >= n_checklists)
        cl_late_count = len(req_subs_by_tid) - on_time_cl_count
        cl_has_late = cl_late_count > 0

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

        if cl_all_on_time:
            on_time_checklist_days += 1
        if dg_on_time:
            on_time_dgpr_days += 1
        if cl_has_late or dg_late:
            late_backfill_days += 1

        c_pts = on_time_cl_count * pts_per_cl
        d_pts = pts_per_dgpr if dg_on_time else 0
        if cl_all_on_time and (not has_dgpr or dg_on_time):
            completed_on_time_days += 1

        day_pts = c_pts + d_pts
        total_points += day_pts
        checklist_points_total += c_pts
        dgpr_points_total += d_pts

        day_fillers = []
        seen_day_fillers = set()
        for s in day_subs:
            nm = (s.signer_name or _display_user_name(s.submitted_by)).strip()
            if nm and nm not in seen_day_fillers:
                seen_day_fillers.add(nm)
                day_fillers.append(nm)
            _note_person(nm, d)
        if dg_rec is not None:
            dg_nm = (dg_rec.filled_by or _display_user_name(dg_rec.updated_by)).strip()
            if dg_nm and dg_nm not in seen_day_fillers:
                seen_day_fillers.add(dg_nm)
                day_fillers.append(dg_nm)
            _note_person(dg_nm, d)

        if day_pts > 0 and day_fillers:
            per_filler = day_pts if len(day_fillers) == 1 else round(day_pts / len(day_fillers), 1)
            for fn in day_fillers:
                if fn in filled_by_map:
                    filled_by_map[fn]["points"] += per_filler

        daily_points_by_date[d.strftime("%Y-%m-%d")] = {
            "points": day_pts,
            "possible": max_daily_points,
            "ratio": f"{day_pts}/{max_daily_points}",
            "cl_on_time": cl_all_on_time,
            "on_time_cl_count": on_time_cl_count,
            "dg_on_time": dg_on_time,
            "has_late": cl_has_late or dg_late,
        }

        if day_subs or dg_filed:
            daily_rows.append({
                "date": d,
                "checklist_submitted": len(req_subs_by_tid),
                "checklist_on_time_count": on_time_cl_count,
                "checklist_required": n_checklists,
                "cl_on_time": cl_all_on_time,
                "cl_late": cl_has_late,
                "dgpr_filed": dg_filed,
                "dg_on_time": dg_on_time,
                "dg_late": dg_late,
                "points": day_pts,
                "possible_points": max_daily_points,
                "score_ratio": f"{day_pts}/{max_daily_points}",
                "checklist_points": c_pts,
                "dgpr_points": d_pts,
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

    full_month_possible_points = days_in_month * max_daily_points
    required_pct = max(1, min(100, int(settings_obj.reward_required_pct or 90)))
    required_points = math.ceil((full_month_possible_points * required_pct) / 100) if full_month_possible_points > 0 else 0
    reward_name = (settings_obj.silver_reward_name or "").strip() or "Monthly O&M Excellence Gift"

    eligible = bool(settings_obj.reward_enabled and required_points > 0 and total_points >= required_points)
    achieved_reward = reward_name if eligible else ""
    points_remaining = max(0, required_points - total_points) if required_points > 0 else 0
    progress_pct = min(100, int(round((total_points / required_points) * 100))) if required_points > 0 else 0
    mtd_pct = round((total_points / elapsed_possible_points) * 100, 1) if elapsed_possible_points > 0 else 0.0
    month_pct = round((total_points / full_month_possible_points) * 100, 1) if full_month_possible_points > 0 else 0.0
    score_ratio = f"{total_points}/{elapsed_possible_points}"

    if reward_record is _UNSET:
        record = MonthlyRewardRecord.objects.filter(site=site, year=year, month=month).select_related("marked_by").first()
    else:
        record = reward_record

    return {
        "site": site,
        "year": year,
        "month": month,
        "month_str": f"{year:04d}-{month:02d}",
        "month_label": month_start.strftime("%B %Y"),
        "has_dgpr": has_dgpr,
        "n_checklists": n_checklists,
        "pts_per_checklist": pts_per_cl,
        "pts_per_dgpr": pts_per_dgpr,
        "reward_enabled": settings_obj.reward_enabled,
        "max_daily_points": max_daily_points,
        "elapsed_days": elapsed_days,
        "days_in_month": days_in_month,
        "elapsed_possible_points": elapsed_possible_points,
        "max_month_points": full_month_possible_points,
        "total_points": total_points,
        "score_ratio": score_ratio,
        "mtd_pct": mtd_pct,
        "month_pct": month_pct,
        "checklist_points_total": checklist_points_total,
        "dgpr_points_total": dgpr_points_total,
        "on_time_checklist_count_total": on_time_checklist_count_total,
        "on_time_checklist_days": on_time_checklist_days,
        "on_time_dgpr_days": on_time_dgpr_days,
        "completed_on_time_days": completed_on_time_days,
        "late_backfill_days": late_backfill_days,
        "eligible": eligible,
        "reward_name": reward_name,
        "required_pct": required_pct,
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


def evaluate_user_reward_history(
    site,
    current_year,
    current_month,
    *,
    months_back=5,
    settings_obj=None,
    today=None,
    req_ids=_UNSET,
    has_dgpr=_UNSET,
):
    """Return monthly reward summaries for recent past months (latest first) using batched range queries."""
    if settings_obj is None:
        settings_obj = GlobalSettings.get_solo()
    if today is None:
        today = timezone.localdate()
    if months_back <= 0:
        return []

    target_months = []
    y, m = current_year, current_month
    for _ in range(months_back):
        m -= 1
        if m == 0:
            m = 12
            y -= 1
        target_months.append((y, m))

    oldest_y, oldest_m = target_months[-1]
    newest_y, newest_m = target_months[0]
    win_start = date(oldest_y, oldest_m, 1)
    win_end = date(newest_y, newest_m, calendar.monthrange(newest_y, newest_m)[1])

    req_ids_resolved = _resolve_site_req_ids(site, req_ids)
    has_dgpr_resolved = (
        DgprInverter.objects.filter(site=site, is_active=True).exists()
        if has_dgpr is _UNSET
        else bool(has_dgpr)
    )

    subs_by_ym = {}
    for sub in (
        Submission.objects.filter(site=site, checklist_date__range=[win_start, win_end])
        .select_related("submitted_by")
        .order_by("checklist_date", "submitted_at")
    ):
        subs_by_ym.setdefault((sub.checklist_date.year, sub.checklist_date.month), []).append(sub)

    dgpr_by_ym = {}
    if has_dgpr_resolved:
        for rec in DgprDailyRecord.objects.filter(
            site=site, date__range=[win_start, win_end]
        ).select_related("updated_by"):
            dgpr_by_ym.setdefault((rec.date.year, rec.date.month), []).append(rec)

    target_years = {yy for yy, _ in target_months}
    records_by_ym = {
        (rec.year, rec.month): rec
        for rec in MonthlyRewardRecord.objects.filter(site=site, year__in=target_years).select_related("marked_by")
    }

    history = []
    for yy, mm in target_months:
        summary = evaluate_site_monthly_rewards(
            site,
            yy,
            mm,
            settings_obj=settings_obj,
            today=today,
            req_ids=req_ids_resolved,
            has_dgpr=has_dgpr_resolved,
            subs_list=subs_by_ym.get((yy, mm), []),
            dgpr_list=dgpr_by_ym.get((yy, mm), []),
            reward_record=records_by_ym.get((yy, mm)),
        )
        if summary["daily_rows"] or summary["reward_given"]:
            history.append(summary)
    return history


def build_incharge_lookup(sites=None):
    """Return {(site_id, name_lower): SiteIncharge} and {site_id: [SiteIncharge, ...]} for active incharges."""
    qs = SiteIncharge.objects.filter(active=True, site__active=True).select_related("site").order_by("site__name", "name")
    if sites is not None:
        site_ids = [s.id if hasattr(s, "id") else s for s in sites]
        qs = qs.filter(site_id__in=site_ids)
    by_site = {}
    by_key = {}
    for inc in qs:
        by_site.setdefault(inc.site_id, []).append(inc)
        by_key[(inc.site_id, inc.name.strip().lower())] = inc
    return by_site, by_key


def resolve_incharge_avatar(site_id, person_name, by_site, by_key):
    """Find matching SiteIncharge photo/description for a person name on a site (or single site incharge)."""
    clean = (person_name or "").strip()
    if clean:
        hit = by_key.get((site_id, clean.lower()))
        if hit:
            return hit.photo_data_uri, hit.site_description, hit.initials
    site_list = by_site.get(site_id) or []
    if len(site_list) == 1 and not clean:
        only = site_list[0]
        return only.photo_data_uri, only.site_description, only.initials
    parts = [p[0].upper() for p in clean.split() if p]
    return "", "", ("".join(parts[:2]) or "?")


def evaluate_fleet_user_rankings(year, month, *, settings_obj=None, today=None):
    """
    Build a cross-site percentage-based ranking list of all Admin-assigned SiteIncharge users
    for `(year, month)`, tracking ALL submitted checklists and DPGR entries across every day
    of the month up to `today` (including historical/backfilled entries for previous days).
    """
    if today is None:
        today = timezone.localdate()

    cache_ttl = getattr(settings, "RANKINGS_CACHE_SECONDS", 0)
    cache_key = None
    if cache_ttl > 0:
        ver = cache.get(_RANKINGS_VER_KEY, 0)
        cache_key = f"om:rankings:{ver}:{year}:{month}:{today.isoformat()}"
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    days_in_month = calendar.monthrange(year, month)[1]
    month_start = date(year, month, 1)
    month_end = date(year, month, days_in_month)
    if today < month_start:
        elapsed_days = 0
        cutoff_end = month_start
    else:
        cutoff_end = min(today, month_end)
        elapsed_days = (cutoff_end - month_start).days + 1

    # Single query loads all active SiteIncharges + their active Sites
    by_site = {}
    ranked_sites_by_id = {}
    for inc in (
        SiteIncharge.objects.filter(active=True, site__active=True)
        .select_related("site")
        .order_by("site__name", "name")
    ):
        by_site.setdefault(inc.site_id, []).append(inc)
        ranked_sites_by_id.setdefault(inc.site_id, inc.site)

    ranked_site_ids = list(ranked_sites_by_id.keys())
    if not ranked_site_ids:
        result = {
            "year": year,
            "month": month,
            "month_str": f"{year:04d}-{month:02d}",
            "month_label": month_start.strftime("%B %Y"),
            "rankings": [],
            "leader_pct": 0.0,
            "leader_points": 0,
            "total_users": 0,
        }
        if cache_key:
            cache.set(cache_key, result, timeout=cache_ttl)
        return result

    # Bulk-load checklist assignments & DGPR availability for all ranked sites
    req_ids_by_site = {}
    for sid, tid in (
        SiteChecklist.objects.filter(site_id__in=ranked_site_ids, active=True, template__active=True)
        .values_list("site_id", "template_id")
    ):
        req_ids_by_site.setdefault(sid, set()).add(tid)

    if any(sid not in req_ids_by_site for sid in ranked_site_ids):
        fallback_id = (
            ChecklistTemplate.objects.filter(active=True)
            .order_by("-version")
            .values_list("id", flat=True)
            .first()
        )
        if fallback_id is not None:
            for sid in ranked_site_ids:
                if sid not in req_ids_by_site:
                    req_ids_by_site[sid] = {fallback_id}

    dgpr_site_ids = set(
        DgprInverter.objects.filter(site_id__in=ranked_site_ids, is_active=True)
        .values_list("site_id", flat=True)
        .distinct()
    )

    subs_by_site = {}
    dgpr_by_site = {}
    if elapsed_days > 0:
        for sub in (
            Submission.objects.filter(site_id__in=ranked_site_ids, checklist_date__range=[month_start, cutoff_end])
            .select_related("submitted_by")
            .only(
                "site_id",
                "template_id",
                "checklist_date",
                "submitted_at",
                "signer_name",
                "submitted_by__first_name",
                "submitted_by__last_name",
                "submitted_by__username",
            )
            .order_by("checklist_date", "submitted_at")
        ):
            subs_by_site.setdefault(sub.site_id, []).append(sub)

        if dgpr_site_ids:
            for rec in (
                DgprDailyRecord.objects.filter(site_id__in=dgpr_site_ids, date__range=[month_start, cutoff_end])
                .select_related("updated_by")
                .only(
                    "site_id",
                    "date",
                    "filled_by",
                    "updated_by__first_name",
                    "updated_by__last_name",
                    "updated_by__username",
                )
            ):
                dgpr_by_site.setdefault(rec.site_id, []).append(rec)

    entries = []
    for sid, site in ranked_sites_by_id.items():
        incharges = by_site[sid]
        req_ids = req_ids_by_site.get(sid, set())
        n_checklists = len(req_ids)
        has_dgpr = sid in dgpr_site_ids
        daily_possible_items = n_checklists + (1 if has_dgpr else 0)
        site_possible_items = elapsed_days * daily_possible_items

        incharge_keys = {inc.name.strip().lower(): inc.name.strip() for inc in incharges}
        single_incharge_key = incharges[0].name.strip().lower() if len(incharges) == 1 else ""

        stats_by_key = {k: {"items": 0, "days": set()} for k in incharge_keys}

        def _credit_item(person_name, day_d):
            clean = (person_name or "").strip().lower()
            target_key = clean if clean in stats_by_key else (single_incharge_key if not clean else "")
            if target_key and target_key in stats_by_key:
                stats_by_key[target_key]["items"] += 1
                stats_by_key[target_key]["days"].add(day_d)

        if elapsed_days > 0:
            seen_cl_day = set()
            for sub in subs_by_site.get(sid, []):
                if req_ids and sub.template_id not in req_ids:
                    continue
                pair = (sub.checklist_date, sub.template_id)
                if pair in seen_cl_day:
                    continue
                seen_cl_day.add(pair)
                filler = (sub.signer_name or "").strip()
                if not filler and not single_incharge_key:
                    filler = _display_user_name(sub.submitted_by)
                _credit_item(filler, sub.checklist_date)

            if has_dgpr:
                for rec in dgpr_by_site.get(sid, []):
                    dg_filler = (rec.filled_by or "").strip()
                    if not dg_filler and not single_incharge_key:
                        dg_filler = _display_user_name(rec.updated_by)
                    _credit_item(dg_filler, rec.date)

        for inc in incharges:
            k = inc.name.strip().lower()
            st = stats_by_key.get(k, {"items": 0, "days": set()})
            completed = st["items"]
            pct = round(min(100.0, (completed / site_possible_items) * 100.0), 1) if site_possible_items > 0 else 0.0
            entries.append({
                "incharge_id": inc.id,
                "name": inc.name,
                "initials": inc.initials,
                "photo_data_uri": inc.photo_data_uri,
                "site_id": site.id,
                "site_name": site.name,
                "site_description": inc.site_description,
                "completion_pct": pct,
                "completed_items": completed,
                "possible_items": site_possible_items,
                "points": completed,
                "days_count": len(st["days"]),
                "entries": completed,
            })

    entries.sort(
        key=lambda r: (
            -float(r["completion_pct"]),
            -r["completed_items"],
            -r["days_count"],
            r["site_name"].lower(),
            r["name"].lower(),
        )
    )

    top_pct = float(entries[0]["completion_pct"]) if entries else 0.0
    prev_score = None
    current_rank = 0
    for idx, row in enumerate(entries, start=1):
        score_tuple = (float(row["completion_pct"]), row["completed_items"], row["days_count"])
        if score_tuple != prev_score:
            current_rank = idx
            prev_score = score_tuple
        row["rank"] = current_rank
        row["is_leader"] = bool(top_pct > 0 and float(row["completion_pct"]) == top_pct)

    result = {
        "year": year,
        "month": month,
        "month_str": f"{year:04d}-{month:02d}",
        "month_label": month_start.strftime("%B %Y"),
        "rankings": entries,
        "leader_pct": entries[0]["completion_pct"] if entries else 0.0,
        "leader_points": entries[0]["completed_items"] if entries else 0,
        "total_users": len(entries),
    }
    if cache_key:
        cache.set(cache_key, result, timeout=cache_ttl)
    return result
