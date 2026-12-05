import re

_FAULT_EXACT = frozenset({
    "non operational",
    "not operational",
    "not ok",
    "not clean",
    "non working",
    "not working",
    "faulty",
    "offline",
    "failed",
    "fail",
    "abnormal",
    "damaged",
    "dirty",
    "dirt found",
    "no",
})

_SPARE_EXACT = frozenset({
    "spare",
    "standby",
    "n/a",
    "na",
    "pending",
    "partially cleaned",
})

_OK_EXACT = frozenset({
    "operational",
    "ok",
    "working",
    "healthy",
    "clean",
    "no dirt",
    "done",
    "pass",
    "yes",
})


def normalize_option(value):
    """Normalize option strings (e.g. 'Non-Operational' -> 'non operational')."""
    return re.sub(r"[\s_-]+", " ", (value or "").strip().lower()).strip()


def classify_choice_kind(value):
    """Classify a choice label into 'fault', 'spare', 'ok', or 'other'."""
    norm = normalize_option(value)
    if not norm:
        return "other"
    if norm in _FAULT_EXACT or norm.startswith(("non ", "not ")):
        return "fault"
    if norm in _SPARE_EXACT:
        return "spare"
    if norm in _OK_EXACT:
        return "ok"
    return "other"


def short_item_label(item):
    """Return a concise item label (e.g. 'PV3 - Status Check' -> 'PV3')."""
    desc = (item.description or "").strip()
    if " - " in desc and desc.lower().endswith(" check"):
        return desc.split(" - ", 1)[0].strip()
    return desc or f"#{item.checkpoint_no}"


def supports_choice_summary(template):
    """Return True only for Inverter checklists (Operational / Non-Operational / Spare summaries)."""
    if not template:
        return False
    resolver = getattr(template, "resolved_category", None)
    return resolver() == "Inverters" if callable(resolver) else False


def summarize_submission_choices(submission, answers=None):
    """
    Compute dynamic per-option counts for Inverter checklists with dropdown
    'choices' items (Operational / Non-Operational / Spare).

    Returns None if the template is not an Inverter checklist or has no
    'choices' items; otherwise returns a dict:
      {
        "total_items": int,
        "option_counts": [{"label": str, "count": int, "kind": str, "items": list[str]}, ...],
        "non_operational_count": int,
        "operational_count": int,
        "spare_count": int,
        "non_operational_labels": list[str],
      }
    """
    if not supports_choice_summary(getattr(submission, "template", None)):
        return None
    if answers is None:
        answers = list(submission.answers.select_related("item").order_by("item__position", "item__checkpoint_no"))

    choice_answers = [a for a in answers if a.item.answer_type == "choices"]
    if not choice_answers:
        return None

    # Preserve option ordering defined on the template items, then append any unexpected submitted values
    ordered_labels = []
    seen_norm = {}
    for ans in choice_answers:
        for opt in ans.item.get_choices_list():
            norm = normalize_option(opt)
            if norm and norm not in seen_norm:
                seen_norm[norm] = opt
                ordered_labels.append(opt)
        if ans.value:
            norm = normalize_option(ans.value)
            if norm and norm not in seen_norm:
                seen_norm[norm] = ans.value.strip()
                ordered_labels.append(ans.value.strip())

    counts_by_norm = {norm: {"label": label, "count": 0, "kind": classify_choice_kind(label), "items": []} for norm, label in seen_norm.items()}

    for ans in choice_answers:
        norm = normalize_option(ans.value)
        if not norm:
            continue
        bucket = counts_by_norm.get(norm)
        if bucket is None:
            label = ans.value.strip()
            bucket = {"label": label, "count": 0, "kind": classify_choice_kind(label), "items": []}
            counts_by_norm[norm] = bucket
            ordered_labels.append(label)
        bucket["count"] += 1
        bucket["items"].append(short_item_label(ans.item))

    option_counts = [counts_by_norm[normalize_option(lbl)] for lbl in ordered_labels]
    non_op_count = sum(b["count"] for b in option_counts if b["kind"] == "fault")
    op_count = sum(b["count"] for b in option_counts if b["kind"] == "ok")
    spare_count = sum(b["count"] for b in option_counts if b["kind"] == "spare")
    non_op_labels = []
    for b in option_counts:
        if b["kind"] == "fault":
            non_op_labels.extend(b["items"])

    return {
        "total_items": len(choice_answers),
        "option_counts": option_counts,
        "non_operational_count": non_op_count,
        "operational_count": op_count,
        "spare_count": spare_count,
        "non_operational_labels": non_op_labels,
    }


def check_numeric_standard(raw_value, standard_text):
    """
    Compare a numeric answer against bounds parsed from ChecklistItem.standard
    (e.g. 'Below 80 C', '< 65', 'Above 10', '20 - 35', 'Max 50').
    Returns (is_exceeded: bool, reason: str).
    """
    txt = (raw_value or "").strip()
    std = (standard_text or "").strip()
    if not txt or not std:
        return False, ""
    try:
        num = float(txt)
    except ValueError:
        return False, ""

    low_std = std.lower()

    # 1. Range patterns: "20 - 35", "20 to 35", "between 20 and 35"
    range_m = re.search(
        r"(?:between\s+)?(-?\d+(?:\.\d+)?)\s*(?:-|–|—|to|and)\s*(-?\d+(?:\.\d+)?)",
        low_std,
    )
    if range_m:
        lo = float(range_m.group(1))
        hi = float(range_m.group(2))
        if lo > hi:
            lo, hi = hi, lo
        if num < lo or num > hi:
            return True, f"Out of range ({std})"
        return False, ""

    # 2. Upper bound patterns: "Below 80", "Max 60", "<= 75", "< 80", "Not more than 80"
    upper_m = re.search(
        r"(below|under|max(?:imum)?|less\s+than|not\s+more\s+than|up\s+to|<=|<)\s*[:=]?\s*(-?\d+(?:\.\d+)?)",
        low_std,
    )
    if upper_m:
        op, limit = upper_m.group(1), float(upper_m.group(2))
        breached = (num >= limit) if op == "<" else (num > limit)
        if breached:
            return True, f"Exceeded standard ({std})"
        return False, ""

    # 3. Lower bound patterns: "Above 10", "Min 10", ">= 10", "> 10", "At least 10"
    lower_m = re.search(
        r"(above|over|min(?:imum)?|greater\s+than|at\s+least|>=|>)\s*[:=]?\s*(-?\d+(?:\.\d+)?)",
        low_std,
    )
    if lower_m:
        op, limit = lower_m.group(1), float(lower_m.group(2))
        breached = (num <= limit) if op == ">" else (num < limit)
        if breached:
            return True, f"Below standard ({std})"
        return False, ""

    return False, ""


def inspect_submission_issues(submission, answers=None):
    """
    Collect all issues (non-operational/abnormal/NO, exceeded numeric standards)
    and all user comments / overall remarks for a single checklist submission.
    """
    if answers is None:
        answers = sorted(submission.answers.all(), key=lambda a: (a.item.position, a.item.checkpoint_no))
    signer = (
        getattr(submission, "signer_name", "")
        or submission.submitted_by.get_full_name()
        or submission.submitted_by.username
    )
    entries = []
    for ans in answers:
        val = (ans.value or "").strip()
        comment = (ans.comment or "").strip()
        is_fault = classify_choice_kind(val) == "fault"
        is_exceeded = False
        exceed_reason = ""
        if ans.item.answer_type == "number":
            is_exceeded, exceed_reason = check_numeric_standard(val, ans.item.standard)

        if not (is_fault or is_exceeded or comment):
            continue

        if is_fault and is_exceeded:
            issue_type = "Abnormal & Exceeded"
            severity = "fault"
        elif is_fault:
            issue_type = "Non-Op / Abnormal"
            severity = "fault"
        elif is_exceeded:
            issue_type = "Exceeded Value"
            severity = "warn"
        else:
            issue_type = "Operator Comment"
            severity = "comment"

        unit = (ans.item.unit or "").strip()
        display_val = f"{val} {unit}".strip() if (val and unit and ans.item.answer_type == "number") else (val or "—")

        entries.append({
            "date": submission.checklist_date,
            "site": submission.site.name,
            "site_id": submission.site_id,
            "template": submission.template.name,
            "template_id": submission.template_id,
            "submission": submission,
            "issue_type": issue_type,
            "severity": severity,
            "checkpoint": ans.item.checkpoint_no,
            "label": short_item_label(ans.item),
            "observation": ans.item.description,
            "value": display_val,
            "raw_value": val,
            "standard": (ans.item.standard or "").strip() or "—",
            "section": ans.item.section or "",
            "exceed_reason": exceed_reason,
            "comment": comment,
            "by": signer,
            "is_fault": is_fault,
            "is_exceeded": is_exceeded,
            "has_comment": bool(comment),
        })

    remark = (submission.remarks or "").strip()
    if remark:
        entries.append({
            "date": submission.checklist_date,
            "site": submission.site.name,
            "site_id": submission.site_id,
            "template": submission.template.name,
            "template_id": submission.template_id,
            "submission": submission,
            "issue_type": "Submission Remark",
            "severity": "comment",
            "checkpoint": "Overall",
            "label": "Overall remarks",
            "observation": "Overall checklist remark",
            "value": "—",
            "raw_value": "",
            "standard": "—",
            "section": "",
            "exceed_reason": "",
            "comment": remark,
            "by": signer,
            "is_fault": False,
            "is_exceeded": False,
            "has_comment": True,
        })

    return entries


def collect_issues_register_rows(submissions):
    """Return chronologically sorted issue & comment rows across all submissions."""
    rows = []
    for sub in submissions:
        rows.extend(inspect_submission_issues(sub))
    return sorted(rows, key=lambda r: (r["date"], r["site"].lower(), r["template"].lower(), str(r["checkpoint"])))


def build_executive_summary(submissions, sites=None):
    """
    Build a per-site, day-by-day Executive Summary highlighting:
      - Non-operational / faulty assets across all checklists
      - Exceeded / out-of-range numeric readings and abnormal checks
      - Operator item comments and overall submission remarks (yellow alert)
    """
    site_map = {}
    ordered_sites = []
    if sites is not None:
        for s in sites:
            site_map[s.id] = s
            ordered_sites.append(s)

    subs_by_site = {}
    for sub in submissions:
        if sub.site_id not in site_map:
            site_map[sub.site_id] = sub.site
            ordered_sites.append(sub.site)
        subs_by_site.setdefault(sub.site_id, []).append(sub)

    result = []
    for site in ordered_sites:
        site_subs = subs_by_site.get(site.id, [])
        by_day = {}
        for sub in site_subs:
            by_day.setdefault(sub.checklist_date, []).append(sub)

        daily_rows = []
        total_non_op = 0
        total_exceeded = 0
        total_comments = 0
        days_with_issues = 0
        days_with_alerts = 0

        for day in sorted(by_day.keys(), reverse=True):
            day_subs = sorted(by_day[day], key=lambda s: s.template.name.lower())
            day_non_op = 0
            day_exceeded = 0
            day_comments = 0
            by_checklist = []
            review_checklists = []

            for sub in day_subs:
                answers = sorted(sub.answers.all(), key=lambda a: (a.item.position, a.item.checkpoint_no))
                assets = []
                for ans in answers:
                    if classify_choice_kind(ans.value) == "fault":
                        assets.append({
                            "label": short_item_label(ans.item),
                            "status": ans.value.strip(),
                            "section": ans.item.section or "",
                            "comment": (ans.comment or "").strip(),
                        })
                if assets:
                    day_non_op += len(assets)
                    by_checklist.append({
                        "submission": sub,
                        "template_name": sub.template.name,
                        "count": len(assets),
                        "assets": assets,
                    })

                entries = inspect_submission_issues(sub, answers=answers)
                if entries:
                    f_cnt = sum(1 for e in entries if e["is_fault"])
                    ex_cnt = sum(1 for e in entries if e["is_exceeded"])
                    cm_cnt = sum(1 for e in entries if e["has_comment"])
                    day_exceeded += ex_cnt
                    day_comments += cm_cnt
                    review_checklists.append({
                        "submission": sub,
                        "template_name": sub.template.name,
                        "fault_count": f_cnt,
                        "exceeded_count": ex_cnt,
                        "comment_count": cm_cnt,
                        "entries": entries,
                    })

            total_non_op += day_non_op
            total_exceeded += day_exceeded
            total_comments += day_comments
            if day_non_op > 0:
                days_with_issues += 1
            has_alert = bool(review_checklists)
            if has_alert:
                days_with_alerts += 1

            daily_rows.append({
                "date": day,
                "submissions_count": len(day_subs),
                "non_operational_count": day_non_op,
                "exceeded_count": day_exceeded,
                "comments_count": day_comments,
                "has_yellow_alert": has_alert,
                "by_checklist": by_checklist,
                "review_checklists": review_checklists,
            })

        result.append({
            "site": site,
            "total_non_operational": total_non_op,
            "total_exceeded": total_exceeded,
            "total_comments": total_comments,
            "has_yellow_alert": days_with_alerts > 0,
            "days_with_issues": days_with_issues,
            "days_with_alerts": days_with_alerts,
            "submitted_days": len(daily_rows),
            "daily_rows": daily_rows,
        })

    return result

