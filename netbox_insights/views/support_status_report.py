"""
Supported / unsupported device status report.

Reads support status from custom fields on Device (configurable — defaults match the
common "Device Health" custom field pair used by several orgs):

    'netbox_insights': {
        'support_status': {
            'status_cf': 'device_health_status',     # select CF: supported / unsupported / ...
            'detail_cf': 'device_health_detail',      # select CF: reason breakdown for unsupported devices
            'supported_values': ['supported'],        # raw CF values counted as "supported"
            'unsupported_values': ['unsupported'],    # raw CF values counted as "unsupported"
        },
    },

Devices whose status_cf value is blank or doesn't match either list fall into a third
"No Status Set" bucket so the pie always accounts for every filtered device.

Reuses the exact same DeviceInsightsFilterSet/Form as the Device Insights list, so any
filter available there (site, role, status, contract type, custom fields, etc.) scopes
both pie charts identically.
"""
from collections import Counter

from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.db.models import Count
from django.shortcuts import render
from django.urls import reverse
from django.views import View

from dcim.models import Device

from ..filtersets import DeviceInsightsFilterSet
from ..forms import DeviceInsightsFilterForm

try:
    from extras.models import CustomField
except ImportError:
    CustomField = None


__all__ = ("SupportStatusReportView",)


_DEFAULTS = {
    "status_cf": "device_health_status",
    "detail_cf": "device_health_detail",
    "supported_values": ["supported"],
    "unsupported_values": ["unsupported"],
}

_STATUS_COLORS = {
    "supported": "#28a745",
    "unsupported": "#dc3545",
    "unknown": "#adb5bd",
}

_STATUS_LABELS = {
    "supported": "Supported",
    "unsupported": "Unsupported",
    "unknown": "No Status Set",
}

_DETAIL_PALETTE = [
    "#dc3545", "#fd7e14", "#ffc107", "#6f42c1",
    "#0d6efd", "#20c997", "#d63384", "#6c757d",
    "#198754", "#0dcaf0",
]


def _config():
    cfg = getattr(settings, "PLUGINS_CONFIG", {}).get("netbox_insights", {}).get("support_status", {})
    return {**_DEFAULTS, **cfg}


def _choice_labels(field_name):
    """value -> label map for a select-type CustomField's configured choices."""
    if CustomField is None or not field_name:
        return {}
    try:
        cf = CustomField.objects.get(name=field_name)
    except CustomField.DoesNotExist:
        return {}
    choice_set = getattr(cf, "choice_set", None)
    if not choice_set:
        return {}
    return {value: label for value, label in (choice_set.extra_choices or [])}


def _pie_slices(counts, palette, labels=None):
    """
    counts: list of (key, n), already sorted largest-first.
    palette: dict[key -> color] or a list of colors assigned in order.
    Returns (slices, total) where each slice carries conic-gradient start/end percentages.
    """
    labels = labels or {}
    total = sum(n for _, n in counts) or 1
    slices = []
    cum = 0.0
    for i, (key, n) in enumerate(counts):
        pct = n / total * 100
        start, cum = cum, cum + pct
        color = palette.get(key) if isinstance(palette, dict) else palette[i % len(palette)]
        slices.append({
            "key": key,
            "label": labels.get(key, key or "(not set)"),
            "count": n,
            "pct": round(pct, 1),
            "color": color or "#6c757d",
            "start": round(start, 3),
            "end": round(cum, 3),
        })
    return slices, (total if counts else 0)


def _gradient_css(slices):
    if not slices:
        return "conic-gradient(#e9ecef 0% 100%)"
    stops = ", ".join(f"{s['color']} {s['start']}% {s['end']}%" for s in slices)
    return f"conic-gradient({stops})"


def build_support_status_summary(queryset, request=None):
    cfg = _config()
    status_cf, detail_cf = cfg["status_cf"], cfg["detail_cf"]
    supported_values = set(cfg["supported_values"])
    unsupported_values = set(cfg["unsupported_values"])

    status_key = f"custom_field_data__{status_cf}"
    detail_key = f"custom_field_data__{detail_cf}"

    bucket_counts = Counter()
    for row in queryset.values(status_key).annotate(n=Count("id")):
        raw = row[status_key]
        if raw in supported_values:
            bucket_counts["supported"] += row["n"]
        elif raw in unsupported_values:
            bucket_counts["unsupported"] += row["n"]
        else:
            bucket_counts["unknown"] += row["n"]

    status_counts = [
        (key, bucket_counts[key]) for key in ("supported", "unsupported", "unknown") if bucket_counts.get(key)
    ]
    status_slices, status_total = _pie_slices(status_counts, _STATUS_COLORS, labels=_STATUS_LABELS)

    detail_rows = (
        queryset.filter(**{f"{status_key}__in": list(unsupported_values)})
        .values(detail_key)
        .annotate(n=Count("id"))
        .order_by("-n")
    )
    detail_counts = [(row[detail_key], row["n"]) for row in detail_rows]
    detail_slices, detail_total = _pie_slices(detail_counts, _DETAIL_PALETTE, labels=_choice_labels(detail_cf))

    # Drill-through links: current filters + the CF filter for the clicked slice, opened against
    # the full Device Insights list.
    list_url = reverse("plugins:netbox_insights:deviceinsight_list")
    base_params = request.GET.copy() if request is not None else None

    def _drill_url(cf_name, values):
        if base_params is None:
            return None
        params = base_params.copy()
        params.setlist(f"cf_{cf_name}", list(values))
        return f"{list_url}?{params.urlencode()}"

    for s in status_slices:
        if s["key"] == "supported":
            s["url"] = _drill_url(status_cf, supported_values)
        elif s["key"] == "unsupported":
            s["url"] = _drill_url(status_cf, unsupported_values)
        else:
            s["url"] = None

    for s in detail_slices:
        s["url"] = _drill_url(detail_cf, [s["key"]]) if s["key"] else None

    return {
        "status_cf": status_cf,
        "detail_cf": detail_cf,
        "status_slices": status_slices,
        "status_total": status_total,
        "status_gradient": _gradient_css(status_slices),
        "detail_slices": detail_slices,
        "detail_total": detail_total,
        "detail_gradient": _gradient_css(detail_slices),
        "unsupported_count": bucket_counts.get("unsupported", 0),
    }


class SupportStatusReportView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "netbox_insights.view_insights"
    template_name = "netbox_insights/support_status_report.html"

    def get(self, request):
        form = DeviceInsightsFilterForm(request.GET or None)

        base_qs = Device.objects.exclude(status__in=("unmanaged", "passive"))
        qs = DeviceInsightsFilterSet(request.GET, base_qs, request=request).qs

        data = build_support_status_summary(qs, request)

        list_url = reverse("plugins:netbox_insights:deviceinsight_list")
        querystring = request.GET.urlencode()

        return render(request, self.template_name, {
            "form": form,
            "support_status": data,
            "device_count": qs.count(),
            "list_url": f"{list_url}?{querystring}" if querystring else list_url,
            "clear_url": reverse("plugins:netbox_insights:support_status_report"),
        })
