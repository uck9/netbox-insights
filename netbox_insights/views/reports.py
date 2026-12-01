import csv
from collections import defaultdict

from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.db.models import Count
from django.http import HttpResponse
from django.shortcuts import render
from django.utils.timezone import now
from django.views import View

from dcim.models import Device
from ..querysets import device_eox_queryset

try:
    from netbox_inventory.models.hardware import MIGRATION_CALC_MONTH
except ImportError:
    MIGRATION_CALC_MONTH = 6


def _lifecycle_years(eox_date):
    """Return (replacement_year, budget_year) from an EoX date, mirroring HardwareLifecycle properties."""
    if not eox_date:
        return None, None
    if eox_date.month <= MIGRATION_CALC_MONTH:
        return eox_date.year - 1, eox_date.year - 2
    return eox_date.year, eox_date.year - 1


__all__ = (
    'EoXReportView',
    'EoXSummaryReportView',
    'EoXByDeviceTypeReportView',
    'EoXByTenantReportView',
    'EoXByYearReportView',
)


def _build_eox_report(site_ids=None, device_type_ids=None, tenant_ids=None, manufacturer_ids=None, active_only=True):
    today = now().date()
    current_year = today.year

    qs = (
        device_eox_queryset()
        .filter(tracked_eox_date__isnull=False)
        .prefetch_related(None)  # assigned_asset prefetch not needed here
        .select_related("site", "tenant", "device_type__manufacturer")
        .order_by("site__name", "tenant__name", "device_type__manufacturer__name", "device_type__model")
    )
    if active_only:
        qs = qs.filter(status="active")
    if site_ids:
        qs = qs.filter(site_id__in=site_ids)
    if manufacturer_ids:
        qs = qs.filter(device_type__manufacturer_id__in=manufacturer_ids)
    if device_type_ids:
        qs = qs.filter(device_type_id__in=device_type_ids)
    if tenant_ids:
        qs = qs.filter(tenant_id__in=tenant_ids)

    # Denominator for EoX %: total active devices per site (one flat query, independent of filters).
    total_active_by_site = dict(
        Device.objects.filter(status="active")
        .values("site_id")
        .annotate(n=Count("id"))
        .values_list("site_id", "n")
    )

    # site_pk → tenant_pk → dt_pk → year → device count
    counts: dict = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: defaultdict(int))))
    site_names: dict = {}
    tenant_names: dict = {}
    dt_names: dict = {}
    dt_eox_dates: dict = {}
    all_years: set = set()
    # Numerator for EoX %: active devices per site whose EoX date has already passed.
    # Accumulated inline — no extra query needed.
    past_eox_active_by_site: dict = defaultdict(int)

    for device in qs.iterator():
        site_pk = device.site_id or 0
        site_names[site_pk] = device.site.name if device.site else "(No Site)"

        tenant_pk = device.tenant_id or 0
        tenant_names[(site_pk, tenant_pk)] = device.tenant.name if device.tenant else "(No Tenant)"

        dt_pk = device.device_type_id
        mfr = (
            device.device_type.manufacturer.name
            if device.device_type and device.device_type.manufacturer
            else ""
        )
        model = device.device_type.model if device.device_type else ""
        dt_names[dt_pk] = f"{mfr} {model}".strip() if mfr else model
        if dt_pk not in dt_eox_dates:
            dt_eox_dates[dt_pk] = device.tracked_eox_date

        year = device.tracked_eox_date.year
        counts[site_pk][tenant_pk][dt_pk][year] += 1
        all_years.add(year)

        if device.status == "active" and device.tracked_eox_date < today:
            past_eox_active_by_site[site_pk] += 1

    all_years_sorted = sorted(all_years)

    sites = []
    for site_pk, tenants_data in sorted(counts.items(), key=lambda x: site_names.get(x[0], "")):
        tenant_list = []
        for tenant_pk, dts_data in sorted(
            tenants_data.items(), key=lambda x: tenant_names.get((site_pk, x[0]), "")
        ):
            dt_list = []
            for dt_pk, year_data in sorted(
                dts_data.items(), key=lambda x: (min(x[1].keys()), dt_names.get(x[0], ""))
            ):
                replacement_year, budget_year = _lifecycle_years(dt_eox_dates.get(dt_pk))
                dt_list.append({
                    "pk": dt_pk,
                    "name": dt_names.get(dt_pk, ""),
                    # List of (year, count) tuples in sorted year order — avoids dict lookups in template
                    "year_counts": [(y, year_data.get(y, 0)) for y in all_years_sorted],
                    "total": sum(year_data.values()),
                    "replacement_year": replacement_year,
                    "budget_year": budget_year,
                })
            tenant_list.append({
                "pk": tenant_pk or None,
                "name": tenant_names.get((site_pk, tenant_pk), "(No Tenant)"),
                "device_types": dt_list,
                "total": sum(sum(yd.values()) for yd in dts_data.values()),
            })

        past_eox = past_eox_active_by_site.get(site_pk, 0)
        total_active = total_active_by_site.get(site_pk or None, 0)
        if total_active:
            eox_pct = round(past_eox / total_active * 100, 1)
            eox_pct_status = "success" if eox_pct == 0 else ("danger" if eox_pct >= 25 else "warning")
        else:
            eox_pct = None
            eox_pct_status = None

        sites.append({
            "pk": site_pk or None,
            "name": site_names.get(site_pk, "(No Site)"),
            "tenants": tenant_list,
            "total": sum(t["total"] for t in tenant_list),
            "eox_pct": eox_pct,
            "eox_pct_status": eox_pct_status,
            "past_eox_count": past_eox,
            "total_active": total_active,
        })

    return {
        "sites": sites,
        "all_years": all_years_sorted,
        "current_year": current_year,
    }


def _build_eox_by_device_type_report(site_ids=None, device_type_ids=None, tenant_ids=None, manufacturer_ids=None, active_only=True):
    today = now().date()

    qs = (
        device_eox_queryset()
        .filter(tracked_eox_date__isnull=False)
        .prefetch_related(None)
        .select_related("site", "tenant", "device_type__manufacturer")
        .order_by("device_type__manufacturer__name", "device_type__model", "site__name", "tenant__name")
    )
    if active_only:
        qs = qs.filter(status="active")
    if site_ids:
        qs = qs.filter(site_id__in=site_ids)
    if manufacturer_ids:
        qs = qs.filter(device_type__manufacturer_id__in=manufacturer_ids)
    if device_type_ids:
        qs = qs.filter(device_type_id__in=device_type_ids)
    if tenant_ids:
        qs = qs.filter(tenant_id__in=tenant_ids)

    # dt_pk → site_pk → tenant_pk → count
    counts: dict = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    dt_info: dict = {}   # pk → {name, manufacturer, eox_date}
    site_names: dict = {}
    tenant_names: dict = {}

    for device in qs.iterator():
        dt_pk = device.device_type_id
        site_pk = device.site_id or 0
        tenant_pk = device.tenant_id or 0

        if dt_pk not in dt_info:
            mfr = (
                device.device_type.manufacturer.name
                if device.device_type and device.device_type.manufacturer
                else ""
            )
            model = device.device_type.model if device.device_type else ""
            eox_date = device.tracked_eox_date
            replacement_year, budget_year = _lifecycle_years(eox_date)
            dt_info[dt_pk] = {
                "pk": dt_pk,
                "name": f"{mfr} {model}".strip() if mfr else model,
                "manufacturer": mfr,
                "eox_date": eox_date,
                "replacement_year": replacement_year,
                "budget_year": budget_year,
            }

        site_names[site_pk] = device.site.name if device.site else "(No Site)"
        tenant_names[(site_pk, tenant_pk)] = device.tenant.name if device.tenant else "(No Tenant)"
        counts[dt_pk][site_pk][tenant_pk] += 1

    device_types = []
    for dt_pk, sites_data in sorted(
        counts.items(),
        key=lambda x: (dt_info[x[0]]["eox_date"], dt_info[x[0]]["name"]),
    ):
        info = dt_info[dt_pk]
        eox_date = info["eox_date"]
        if eox_date < today:
            status = "danger"
        elif eox_date.year == today.year:
            status = "warning"
        else:
            status = "success"

        site_list = []
        for site_pk, tenants_data in sorted(sites_data.items(), key=lambda x: site_names.get(x[0], "")):
            tenant_list = []
            for tenant_pk, count in sorted(
                tenants_data.items(), key=lambda x: tenant_names.get((site_pk, x[0]), "")
            ):
                tenant_list.append({
                    "pk": tenant_pk or None,
                    "name": tenant_names.get((site_pk, tenant_pk), "(No Tenant)"),
                    "count": count,
                })
            site_list.append({
                "pk": site_pk or None,
                "name": site_names.get(site_pk, "(No Site)"),
                "tenants": tenant_list,
                "total": sum(t["count"] for t in tenant_list),
            })

        total = sum(s["total"] for s in site_list)
        device_types.append({
            **info,
            "eox_status": status,
            "sites": site_list,
            "total": total,
        })

    return {
        "device_types": device_types,
        "today": today,
    }


def _csv_response(filename):
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response, csv.writer(response)


def _eox_summary_csv(data):
    response, writer = _csv_response("eox_summary_report.csv")
    writer.writerow(["Site", "Tenant", "Device Type", "Replacement Year", "Budget Year"] + [str(y) for y in data["all_years"]] + ["Total"])
    for site in data["sites"]:
        for tenant in site["tenants"]:
            for dt in tenant["device_types"]:
                writer.writerow(
                    [site["name"], tenant["name"], dt["name"],
                     dt.get("replacement_year") or "-", dt.get("budget_year") or "-"]
                    + [count for _, count in dt["year_counts"]]
                    + [dt["total"]]
                )
    return response


def _eox_by_device_type_csv(data):
    response, writer = _csv_response("eox_by_device_type_report.csv")
    writer.writerow(["Device Type", "Manufacturer", "EoX Date", "EoX Status", "Replacement Year", "Budget Year", "Site", "Tenant", "Count"])
    for dt in data["device_types"]:
        for site in dt["sites"]:
            for tenant in site["tenants"]:
                writer.writerow([
                    dt["name"], dt["manufacturer"], dt["eox_date"], dt["eox_status"],
                    dt.get("replacement_year") or "-", dt.get("budget_year") or "-",
                    site["name"], tenant["name"], tenant["count"],
                ])
    return response


def _eox_by_tenant_csv(data):
    response, writer = _csv_response("eox_by_tenant_report.csv")
    writer.writerow(["Tenant", "Year", "Device Type", "EoX Date", "EoX Status", "Replacement Year", "Budget Year", "Count"])
    for tenant in data["tenants"]:
        for year_group in tenant["year_groups"]:
            for dt in year_group["device_types"]:
                writer.writerow([
                    tenant["name"], year_group["year"],
                    dt["name"], dt["eox_date"], dt["eox_status"],
                    dt.get("replacement_year") or "-", dt.get("budget_year") or "-",
                    dt["count"],
                ])
    return response


def _eox_by_year_csv(data):
    response, writer = _csv_response("eox_by_year_report.csv")
    writer.writerow(["Year", "Device Type", "EoX Date", "EoX Status", "Replacement Year", "Budget Year", "Tenant", "Count"])
    for year in data["years"]:
        for dt in year["device_types"]:
            for tenant in dt["tenants"]:
                writer.writerow([
                    year["year"], dt["name"], dt["eox_date"], dt["eox_status"],
                    dt.get("replacement_year") or "-", dt.get("budget_year") or "-",
                    tenant["name"], tenant["count"],
                ])
    return response


class EoXSummaryReportView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "dcim.view_device"
    template_name = "netbox_insights/eox_summary_report.html"

    def get(self, request):
        data = _build_eox_report()
        if request.GET.get("format") == "csv":
            return _eox_summary_csv(data)
        return render(request, self.template_name, data)


class EoXByDeviceTypeReportView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "dcim.view_device"
    template_name = "netbox_insights/eox_by_device_type_report.html"

    def get(self, request):
        data = _build_eox_by_device_type_report()
        if request.GET.get("format") == "csv":
            return _eox_by_device_type_csv(data)
        return render(request, self.template_name, data)


def _eox_status(eox_date, today):
    if eox_date < today:
        return "danger"
    if eox_date.year == today.year:
        return "warning"
    return "success"


def _build_eox_by_tenant_report(site_ids=None, device_type_ids=None, tenant_ids=None, manufacturer_ids=None, active_only=True):
    today = now().date()

    qs = (
        device_eox_queryset()
        .filter(tracked_eox_date__isnull=False)
        .prefetch_related(None)
        .select_related("site", "tenant", "device_type__manufacturer")
        .order_by("tenant__name", "tracked_eox_date", "device_type__manufacturer__name", "device_type__model")
    )
    if active_only:
        qs = qs.filter(status="active")
    if site_ids:
        qs = qs.filter(site_id__in=site_ids)
    if manufacturer_ids:
        qs = qs.filter(device_type__manufacturer_id__in=manufacturer_ids)
    if device_type_ids:
        qs = qs.filter(device_type_id__in=device_type_ids)
    if tenant_ids:
        qs = qs.filter(tenant_id__in=tenant_ids)

    # tenant_pk → year → dt_pk → count
    counts: dict = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    tenant_info: dict = {}
    dt_info: dict = {}

    for device in qs.iterator():
        tenant_pk = device.tenant_id or 0
        dt_pk = device.device_type_id
        year = device.tracked_eox_date.year

        if tenant_pk not in tenant_info:
            tenant_info[tenant_pk] = {
                "pk": tenant_pk or None,
                "name": device.tenant.name if device.tenant else "(No Tenant)",
            }

        if dt_pk not in dt_info:
            mfr = (
                device.device_type.manufacturer.name
                if device.device_type and device.device_type.manufacturer
                else ""
            )
            model = device.device_type.model if device.device_type else ""
            eox_date = device.tracked_eox_date
            replacement_year, budget_year = _lifecycle_years(eox_date)
            dt_info[dt_pk] = {
                "pk": dt_pk,
                "name": f"{mfr} {model}".strip() if mfr else model,
                "eox_date": eox_date,
                "eox_status": _eox_status(eox_date, today),
                "replacement_year": replacement_year,
                "budget_year": budget_year,
            }

        counts[tenant_pk][year][dt_pk] += 1

    tenants = []
    for tenant_pk, years_data in sorted(counts.items(), key=lambda x: tenant_info[x[0]]["name"]):
        year_groups = []
        for year, dt_counts in sorted(years_data.items()):
            dt_rows = []
            for dt_pk, count in sorted(
                dt_counts.items(),
                key=lambda x: (dt_info[x[0]]["eox_date"], dt_info[x[0]]["name"]),
            ):
                dt_rows.append({**dt_info[dt_pk], "count": count})
            year_groups.append({
                "year": year,
                "year_status": "danger" if year < today.year else ("warning" if year == today.year else "success"),
                "device_types": dt_rows,
                "total": sum(dt_counts.values()),
            })
        tenants.append({
            **tenant_info[tenant_pk],
            "year_groups": year_groups,
            "total": sum(sum(dc.values()) for dc in years_data.values()),
        })

    return {"tenants": tenants}


class EoXByTenantReportView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "dcim.view_device"
    template_name = "netbox_insights/eox_by_tenant_report.html"

    def get(self, request):
        data = _build_eox_by_tenant_report()
        if request.GET.get("format") == "csv":
            return _eox_by_tenant_csv(data)
        return render(request, self.template_name, data)


def _build_eox_by_year_report(site_ids=None, device_type_ids=None, tenant_ids=None, manufacturer_ids=None, active_only=True):
    today = now().date()

    qs = (
        device_eox_queryset()
        .filter(tracked_eox_date__isnull=False)
        .prefetch_related(None)
        .select_related("site", "tenant", "device_type__manufacturer")
        .order_by("tracked_eox_date", "device_type__manufacturer__name", "device_type__model", "tenant__name")
    )
    if active_only:
        qs = qs.filter(status="active")
    if site_ids:
        qs = qs.filter(site_id__in=site_ids)
    if manufacturer_ids:
        qs = qs.filter(device_type__manufacturer_id__in=manufacturer_ids)
    if device_type_ids:
        qs = qs.filter(device_type_id__in=device_type_ids)
    if tenant_ids:
        qs = qs.filter(tenant_id__in=tenant_ids)

    # year → dt_pk → tenant_pk → count
    counts: dict = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    dt_info: dict = {}
    tenant_info: dict = {}

    for device in qs.iterator():
        year = device.tracked_eox_date.year
        dt_pk = device.device_type_id
        tenant_pk = device.tenant_id or 0

        if dt_pk not in dt_info:
            mfr = (
                device.device_type.manufacturer.name
                if device.device_type and device.device_type.manufacturer
                else ""
            )
            model = device.device_type.model if device.device_type else ""
            eox_date = device.tracked_eox_date
            replacement_year, budget_year = _lifecycle_years(eox_date)
            dt_info[dt_pk] = {
                "pk": dt_pk,
                "name": f"{mfr} {model}".strip() if mfr else model,
                "eox_date": eox_date,
                "eox_status": _eox_status(eox_date, today),
                "replacement_year": replacement_year,
                "budget_year": budget_year,
            }

        if tenant_pk not in tenant_info:
            tenant_info[tenant_pk] = {
                "pk": tenant_pk or None,
                "name": device.tenant.name if device.tenant else "(No Tenant)",
            }

        counts[year][dt_pk][tenant_pk] += 1

    years = []
    for year, dts_data in sorted(counts.items()):
        dt_rows = []
        for dt_pk, tenant_counts in sorted(
            dts_data.items(),
            key=lambda x: (dt_info[x[0]]["eox_date"], dt_info[x[0]]["name"]),
        ):
            tenant_rows = []
            for tenant_pk, count in sorted(
                tenant_counts.items(), key=lambda x: tenant_info[x[0]]["name"]
            ):
                tenant_rows.append({**tenant_info[tenant_pk], "count": count})
            dt_rows.append({
                **dt_info[dt_pk],
                "tenants": tenant_rows,
                "total": sum(tenant_counts.values()),
            })
        years.append({
            "year": year,
            "year_status": "danger" if year < today.year else ("warning" if year == today.year else "success"),
            "device_types": dt_rows,
            "total": sum(sum(tc.values()) for tc in dts_data.values()),
        })

    return {"years": years}


class EoXByYearReportView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "dcim.view_device"
    template_name = "netbox_insights/eox_by_year_report.html"

    def get(self, request):
        data = _build_eox_by_year_report()
        if request.GET.get("format") == "csv":
            return _eox_by_year_csv(data)
        return render(request, self.template_name, data)


_REPORT_CONFIG = {
    "summary":        ("By Site",        _build_eox_report,               _eox_summary_csv),
    "by_device_type": ("By Device Type", _build_eox_by_device_type_report, _eox_by_device_type_csv),
    "by_tenant":      ("By Tenant",      _build_eox_by_tenant_report,      _eox_by_tenant_csv),
    "by_year":        ("By Year",        _build_eox_by_year_report,        _eox_by_year_csv),
}


# ── Contract Coverage Report ──────────────────────────────────────────────────

def _coverage_status(covered, total):
    if not total:
        return None, None
    pct = round(covered / total * 100, 1)
    status = "success" if pct >= 90 else ("warning" if pct >= 50 else "danger")
    return pct, status


def _dual_coverage(covered, uncovered, unknown, excluded):
    """Return (eligible_pct, eligible_status, total_pct, total_status).

    Eligible denominator excludes intentionally-excluded devices.
    Total denominator covers all asset-linked devices.
    """
    eligible = covered + uncovered + unknown
    total = eligible + excluded
    elig_pct, elig_status = _coverage_status(covered, eligible)
    total_pct, total_status = _coverage_status(covered, total)
    return elig_pct, elig_status, total_pct, total_status


class EoXReportView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "dcim.view_device"
    template_name = "netbox_insights/eox_report.html"

    def get(self, request):
        from ..forms.reports import EoXReportFilterForm

        report_key = request.GET.get("report", "summary")
        if report_key not in _REPORT_CONFIG:
            report_key = "summary"

        form = EoXReportFilterForm(request.GET or None)

        # "submitted" sentinel: distinguishes first load (default active_only=True)
        # from a form submission where the checkbox may be intentionally unchecked.
        submitted = "submitted" in request.GET

        filters = {}
        if form.is_valid():
            if sites := form.cleaned_data.get("site"):
                filters["site_ids"] = [s.pk for s in sites]
            if manufacturers := form.cleaned_data.get("manufacturer"):
                filters["manufacturer_ids"] = [m.pk for m in manufacturers]
            if dts := form.cleaned_data.get("device_type"):
                filters["device_type_ids"] = [dt.pk for dt in dts]
            if tenants := form.cleaned_data.get("tenant"):
                filters["tenant_ids"] = [t.pk for t in tenants]
            filters["active_only"] = form.cleaned_data.get("active_only", False) if submitted else True
        else:
            filters["active_only"] = True

        label, builder, csv_func = _REPORT_CONFIG[report_key]
        data = builder(**filters) if submitted else {}

        if submitted and request.GET.get("format") == "csv":
            return csv_func(data)

        # Build per-tab URLs that preserve active filters but swap the report type.
        tab_urls = {}
        for key in _REPORT_CONFIG:
            params = request.GET.copy()
            params["report"] = key
            params.pop("format", None)
            tab_urls[key] = "?" + params.urlencode()

        # CSV export URL: current params + format=csv
        csv_params = request.GET.copy()
        csv_params["format"] = "csv"
        csv_url = "?" + csv_params.urlencode()

        return render(request, self.template_name, {
            **data,
            "form": form,
            "active_only": filters["active_only"],
            "report_key": report_key,
            "report_label": label,
            "tab_urls": tab_urls,
            "csv_url": csv_url,
            "submitted": submitted,
        })
