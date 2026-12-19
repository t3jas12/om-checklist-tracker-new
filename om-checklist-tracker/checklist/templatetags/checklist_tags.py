import re

from django import template

from checklist.models import SiteIncharge
from checklist.services.portfolio import get_stakeholder_account, is_stakeholder

register = template.Library()

_TALF_PREFIX_RE = re.compile(r"^talf[\s_-]+", re.IGNORECASE)


@register.filter
def strip_talf_prefix(value):
    raw = str(value or "").strip()
    cleaned = _TALF_PREFIX_RE.sub("", raw).strip()
    return cleaned or raw


@register.filter
def user_is_stakeholder(user):
    return is_stakeholder(user)


@register.simple_tag
def operator_header_profile(request):
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated or user.is_staff:
        return {"photo_data_uri": "", "initials": "", "title": ""}
    acc = get_stakeholder_account(user)
    if acc is not None:
        return {"photo_data_uri": "", "initials": acc.initials, "title": acc.effective_name}
    display_name = strip_talf_prefix(user.get_full_name() or user.username)
    fallback_initials = "".join(p[0].upper() for p in display_name.split() if p)[:2] or "?"
    try:
        site = user.site_assignment.site
    except Exception:
        return {"photo_data_uri": "", "initials": fallback_initials, "title": display_name}

    incharges = list(SiteIncharge.objects.filter(site=site, active=True).order_by("name"))
    if not incharges:
        return {"photo_data_uri": "", "initials": fallback_initials, "title": display_name}

    last_filled = (request.session.get("last_filled_by") or "").strip().lower()
    chosen = None
    if last_filled:
        chosen = next((i for i in incharges if i.name.strip().lower() == last_filled), None)
    if chosen is None:
        chosen = next((i for i in incharges if i.photo_data_uri), incharges[0])
    return {
        "photo_data_uri": chosen.photo_data_uri,
        "initials": chosen.initials,
        "title": chosen.name,
    }


@register.filter
def get_item(mapping, item_id):
    if not hasattr(mapping, "get"):
        return ""
    value = mapping.get(str(item_id), mapping.get(f"item_{item_id}", ""))
    return value.get("value", "") if isinstance(value, dict) else value


@register.filter
def get_comment(mapping, item_id):
    if not hasattr(mapping, "get"):
        return ""
    value = mapping.get(str(item_id), mapping.get(f"comment_{item_id}", ""))
    return value.get("comment", "") if isinstance(value, dict) else value


_MEGA_UNIT_MAP = {
    "kw": "MW",
    "kwp": "MWp",
    "kwh": "MWh",
}


@register.filter
def fmt_power_kpi(value, spec="kW,1"):
    """
    Format power/energy KPI values. When the integer part exceeds 8 digits (>= 100,000,000),
    automatically convert kW/kWp/kWh to MW/MWp/MWh rounded to 3 decimal places.
    """
    if value is None or value == "":
        return "—"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)

    parts = [p.strip() for p in str(spec or "kW,1").split(",")]
    base_unit = parts[0] if parts and parts[0] else "kW"
    try:
        dec = int(parts[1]) if len(parts) > 1 else 1
    except ValueError:
        dec = 1

    if abs(num) >= 100000000:
        mw_unit = _MEGA_UNIT_MAP.get(base_unit.lower(), "MW")
        return f"{num / 1000.0:.3f} {mw_unit}"
    return f"{num:.{dec}f} {base_unit}"
