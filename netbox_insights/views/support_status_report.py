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
filter available there (site, role, status, contract type, custom fields, saved filters,
etc.) scopes both pie charts identically.
"""
from collections import Counter

from django import forms
from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.contrib.contenttypes.models import ContentType
from django.db.models import Count
from django.shortcuts import render
from django.urls import reverse
from django.views import View

from dcim.models import Device

from ..filtersets import DeviceInsightsFilterSet
from ..forms import DeviceInsightsFilterForm
from ..querysets import device_insights_queryset

try:
    from extras.models import CustomField, SavedFilter
except ImportError:
    CustomField = SavedFilter = None


__all__ = ("SupportStatusReportView",)


# Widget classes NetBox uses for its AJAX/select2-backed "dynamic" multi-value fields
# (DynamicModelMultipleChoiceField, DynamicMultipleChoiceField, ...). Their *field* classes
# (not just the widget) always render the value as an empty <select> populated only on-demand
# by select2/AJAX JS — the "is/is not" + "filter-value-container" markup NetBox's filter-form
# renderer wraps around every field hardcodes this per field *class*, regardless of what widget
# instance is assigned. Rendered standalone here (outside the full generic/object_list.html page,
# which wires up that JS), the widget never receives its selected values back from the browser,
# so each "Apply" submits the field empty while the GET params from the *previous* submission are
# still sitting in the querystring/browser history — making repeated clicks look like the filter
# "keeps appending". Plain ModelMultipleChoiceField/MultipleChoiceField fields (site, tenant, role,
# manufacturer, device type, status, contract type, ...) don't use this dynamic machinery and are
# safe to render as-is; only the handful of Dynamic* fields need to be dropped from this report's
# bar. They're still filterable via the full Device Insights list drill-through links.
_DYNAMIC_WIDGET_NAMES = {"APISelectMultiple", "APISelect"}


def _saved_filter_field(user):
    """
    Plain (JS-free) single-select of SavedFilters applicable to Device, honouring the same
    visibility rules NetBox itself uses (shared filters, plus the user's own private ones).

    DeviceInsightsFilterSet — via NetBoxModelFilterSet.__init__ — expands a submitted
    `filter_id` into that SavedFilter's stored parameters itself, so posting the SavedFilter's
    pk through a plain <select> is all that's needed; no AJAX/select2 widget required.
    """
    if SavedFilter is None:
        return None
    device_ct = ContentType.objects.get_for_model(Device)
    queryset = (
        SavedFilter.objects.restrict_to_shared(user)
        .filter(object_types=device_ct, enabled=True)
        .order_by("weight", "name")
    )
    return forms.ModelChoiceField(
        queryset=queryset,
        required=False,
        label="Saved Filter",
        empty_label="---------",
        help_text="Applies a saved Device filter's stored parameters alongside anything selected below.",
        widget=forms.Select(attrs={"class": "form-select form-select-sm"}),
    )


def _plain_filter_form(request):
    """
    DeviceInsightsFilterForm, with its dynamic/select2-only fields (owner, whitelisted custom
    fields) removed, and the saved-filter picker swapped for a plain, JS-free equivalent.

    Every remaining <select multiple> is also given an explicit `size` attribute. NetBox's
    global static JS (project-static/src/select/static.ts, initStaticSelects()) auto-upgrades
    *any* <select> lacking a `size` attribute into a TomSelect tag-picker -- including plain
    ModelMultipleChoiceField/MultipleChoiceField widgets like site/tenant/role/manufacturer/
    device type/status/contract type, which don't opt out of this on their own. That JS widget
    keeps its own internal "selected items" state in the browser; reloading this page via a
    plain GET re-initializes it fresh each time, but its state isn't always resynced cleanly
    with the server-rendered <option selected> values, which is what produced the "filters keep
    appending on repeated Apply clicks" symptom. Setting `size` is NetBox's own documented way
    to keep a <select> as a native, unenhanced control (this plugin's other report filter bars,
    in forms/reports.py, already do exactly this via their shared `_MULTI` widget attrs).

    Fields whose name is recognised by NetBox's own core FilterSet for the model (registered
    globally once the full URL conf has loaded -- site/tenant/role/manufacturer/device type/
    status all qualify) get auto-wrapped in a `FilterModifierWidget` by FilterModifierMixin,
    adding an "is / is not" lookup dropdown around the real <select>. That's a legitimate
    feature, but it means `size` has to land on the *wrapped* widget (`.original_widget`), not
    the wrapper -- otherwise the mutation silently lands on the wrong object and the inner
    <select> stays exposed to TomSelect. We unwrap it entirely here instead, since this
    lightweight report bar (like this plugin's other report filter bars) doesn't otherwise
    support per-field lookup modifiers.
    """
    form = DeviceInsightsFilterForm(request.GET or None)
    for name, field in list(form.fields.items()):
        if name == "filter_id":
            continue  # handled separately below

        widget = field.widget
        while hasattr(widget, "original_widget"):
            widget = widget.original_widget
        field.widget = widget

        if type(widget).__name__ in _DYNAMIC_WIDGET_NAMES:
            del form.fields[name]
            form.custom_fields.pop(name, None)
            for group in list(getattr(form, "custom_field_groups", {}).keys()):
                form.custom_field_groups[group] = [f for f in form.custom_field_groups[group] if f != name]
                if not form.custom_field_groups[group]:
                    del form.custom_field_groups[group]
            continue

        if isinstance(widget, forms.SelectMultiple):
            widget.attrs.setdefault("size", 6)
            classes = widget.attrs.get("class", "")
            if "form-select" not in classes:
                widget.attrs["class"] = f"{classes} form-select form-select-sm".strip()

    saved_filter_field = _saved_filter_field(request.user)
    if saved_filter_field is not None:
        form.fields["filter_id"] = saved_filter_field
        form.order_fields(["filter_id"] + [n for n in form.fields if n != "filter_id"])
    else:
        form.fields.pop("filter_id", None)

    return form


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


def _site_breakdown(queryset, status_cf, supported_values, unsupported_values, drill_url):
    """
    Per-site supported/unsupported/unknown counts, sorted with the worst (most unsupported, by
    percentage) sites first so problem areas surface immediately.
    """
    status_key = f"custom_field_data__{status_cf}"
    rows = (
        queryset.values("site_id", "site__name", status_key)
        .annotate(n=Count("id"))
    )

    sites = {}
    for row in rows:
        entry = sites.setdefault(row["site_id"], {
            "site_id": row["site_id"],
            "site_name": row["site__name"] or "(No Site)",
            "supported": 0,
            "unsupported": 0,
            "unknown": 0,
        })
        raw = row[status_key]
        if raw in supported_values:
            entry["supported"] += row["n"]
        elif raw in unsupported_values:
            entry["unsupported"] += row["n"]
        else:
            entry["unknown"] += row["n"]

    result = []
    for entry in sites.values():
        total = entry["supported"] + entry["unsupported"] + entry["unknown"]
        pct_unsupported = round(entry["unsupported"] / total * 100, 1) if total else 0.0
        result.append({
            **entry,
            "total": total,
            "pct_unsupported": pct_unsupported,
            "supported_url": drill_url(status_cf, supported_values, site_id=entry["site_id"]),
            "unsupported_url": drill_url(status_cf, unsupported_values, site_id=entry["site_id"]),
        })

    result.sort(key=lambda s: (-s["pct_unsupported"], -s["unsupported"], s["site_name"]))
    return result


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

    # Drill-through links: current filters + the CF filter (and optionally a site) for the
    # clicked slice/cell, opened against the full Device Insights list.
    list_url = reverse("plugins:netbox_insights:deviceinsight_list")
    base_params = request.GET.copy() if request is not None else None

    def _drill_url(cf_name, values, site_id=None):
        if base_params is None:
            return None
        params = base_params.copy()
        params.setlist(f"cf_{cf_name}", list(values))
        if site_id is not None:
            params.setlist("site_id", [str(site_id)])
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

    site_breakdown = _site_breakdown(queryset, status_cf, supported_values, unsupported_values, _drill_url)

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
        "site_breakdown": site_breakdown,
    }


class SupportStatusReportView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "netbox_insights.view_insights"
    template_name = "netbox_insights/support_status_report.html"

    def get(self, request):
        form = _plain_filter_form(request)

        # device_insights_queryset() annotates tracked_eox_date / support_contract_type /
        # support_contract_end_date -- DeviceInsightsFilterSet's contract_type, eox_overdue, and
        # has_active_contract filters all `.filter()` against those annotated names, so a bare
        # Device queryset raises FieldError as soon as one of those filters is applied. It also
        # already excludes unmanaged/passive devices, matching the Device Insights list.
        base_qs = device_insights_queryset()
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
