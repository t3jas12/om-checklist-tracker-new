from django import template

from dgpr.models import can_access_dgpr

register = template.Library()


@register.filter
def has_dgpr_access(user):
    return can_access_dgpr(user)


@register.filter
def get_item(mapping, key):
    if isinstance(mapping, dict):
        return mapping.get(key)
    return None


@register.filter
def as_pct(value, decimals=2):
    if value is None or value == "":
        return "—"
    try:
        return f"{float(value) * 100:.{int(decimals)}f}%"
    except (TypeError, ValueError):
        return "—"

