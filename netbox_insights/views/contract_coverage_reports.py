"""
Device Contract Coverage report: By Site, Uncovered Devices and By Contract Year tabs.

The tabs deliberately do NOT build on device_insights_queryset(): its ~17 correlated
lifecycle/contract subqueries per device made every tab take ~13s on ~4.9k devices.
Instead each tab starts from a lean Device queryset and loads contract assignments and
hardware lifecycle data in one batch query each, then resolves them in Python.
"""
from collections import defaultdict
from datetime import date

from dcim.models import Device, DeviceType
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.contrib.contenttypes.models import ContentType
from django.db.models import F
from django.db.models.functions import Coalesce
from django.shortcuts import render
from django.utils.timezone import now
from django.views import View
from netbox_inventory.models import hardware
from netbox_inventory.models.contracts import ContractAssignment

from ..querysets import SUPPORT_CONTRACT_TYPES
from .reports import _csv_response, _dual_coverage

__all__ = ('ContractCoverageReportView',)

# ALC contracts on Cisco hardware expiring before this year are flagged as EA candidates.
_EA_CUTOFF_YEAR = 2031

_CONTRACT_TYPE_LABELS = {"support-ea": "EA", "support-alc": "ALC"}

# By Contract Year: which effective contract types to list.
CONTRACT_SCOPE_ALC = "alc"
CONTRACT_SCOPE_ALL = "all"
_SCOPE_TYPES = {
    CONTRACT_SCOPE_ALC: ("support-alc",),
    CONTRACT_SCOPE_ALL: SUPPORT_CONTRACT_TYPES,
}


# ── Shared query helpers ──────────────────────────────────────────────────────

def _device_qs(site_ids=None, manufacturer_ids=None, device_type_ids=None, tenant_ids=None, active_only=True):
    """Filtered device scope, matching device_insights_queryset()'s unmanaged/passive exclusion."""
    qs = Device.objects.exclude(status__in=("unmanaged", "passive"))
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
    return qs


def _effective_contracts(device_qs, today=None):
    """
    Map device_id → (effective assignment, [all assignments on that same contract]).

    Same rule as device_insights_queryset(): the soonest-ending active support assignment
    (no end date = perpetual, sorts last); if none is active, the most recently expired one.
    Effective end date = assignment end_date, else the contract's end_date.
    """
    today = today or now().date()
    assignments = (
        ContractAssignment.objects.filter(
            asset__device__in=device_qs.values("pk"),
            contract__contract_type__in=SUPPORT_CONTRACT_TYPES,
        )
        .annotate(
            _effective_end_date=Coalesce("end_date", "contract__end_date"),
            _device_id=F("asset__device_id"),
        )
        .select_related("contract", "contract__vendor", "sku")
        .only(
            "id", "start_date", "end_date", "contract_id", "sku_id", "asset_id",
            "contract__contract_id", "contract__contract_type", "contract__description",
            "contract__status", "contract__start_date", "contract__end_date", "contract__vendor_id",
            "contract__vendor__name", "sku__sku", "sku__description", "sku__service_level",
        )
        .order_by("pk")
    )

    by_device = defaultdict(list)
    for a in assignments:
        by_device[a._device_id].append(a)

    result = {}
    for device_id, items in by_device.items():
        active = [a for a in items if a._effective_end_date is None or a._effective_end_date >= today]
        if active:
            chosen = min(active, key=lambda a: (a._effective_end_date or date.max, a.pk))
        else:
            chosen = max(items, key=lambda a: (a._effective_end_date, a.pk))
        same_contract = [
            a for a in items
            if a.contract_id == chosen.contract_id and a._effective_end_date == chosen._effective_end_date
        ]
        result[device_id] = (chosen, same_contract)
    return result


def _lifecycle_by_device_type(device_type_ids):
    device_type_ct = ContentType.objects.get_for_model(DeviceType)
    return {
        lc.assigned_object_id: lc
        for lc in hardware.HardwareLifecycle.objects.filter(
            assigned_object_type=device_type_ct,
            assigned_object_id__in=device_type_ids,
        )
    }


def _device_type_label(manufacturer, model):
    return f"{manufacturer} {model}".strip() if manufacturer else (model or "")


def _asset_state(asset_id, support_state):
    if not asset_id:
        return "no_asset"
    return support_state or "unknown"


# ── Tab: By Site ──────────────────────────────────────────────────────────────

def _build_contract_by_site_report(**filters):
    rows = (
        _device_qs(**filters)
        .order_by("site__name", "tenant__name")
        .values_list("site_id", "site__name", "tenant_id", "tenant__name",
                     "assigned_asset__id", "assigned_asset__support_state")
    )

    ASSET_STATES = ("covered", "uncovered", "excluded", "unknown")
    counts: dict = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    site_names: dict = {}
    tenant_names: dict = {}

    for site_id, site_name, tenant_id, tenant_name, asset_id, support_state in rows:
        site_pk = site_id or 0
        site_names[site_pk] = site_name or "(No Site)"
        tenant_pk = tenant_id or 0
        tenant_names[(site_pk, tenant_pk)] = tenant_name or "(No Tenant)"
        counts[site_pk][tenant_pk][_asset_state(asset_id, support_state)] += 1

    sites = []
    for site_pk, tenants_data in sorted(counts.items(), key=lambda x: site_names.get(x[0], "")):
        tenant_list = []
        site_totals: dict = defaultdict(int)
        for tenant_pk, state_counts in sorted(tenants_data.items(), key=lambda x: tenant_names.get((site_pk, x[0]), "")):
            no_asset = state_counts.get("no_asset", 0)
            covered = state_counts.get("covered", 0)
            uncovered = state_counts.get("uncovered", 0)
            excluded = state_counts.get("excluded", 0)
            unknown = state_counts.get("unknown", 0)
            with_asset = covered + uncovered + excluded + unknown
            for s in ASSET_STATES:
                site_totals[s] += state_counts.get(s, 0)
            site_totals["no_asset"] += no_asset
            elig_pct, elig_status, tot_pct, tot_status = _dual_coverage(covered, uncovered, unknown, excluded)
            tenant_list.append({
                "pk": tenant_pk or None,
                "name": tenant_names.get((site_pk, tenant_pk), "(No Tenant)"),
                "total": with_asset + no_asset,
                "with_asset": with_asset,
                "covered": covered,
                "uncovered": uncovered,
                "excluded": excluded,
                "unknown": unknown,
                "no_asset": no_asset,
                "eligible_pct": elig_pct,
                "eligible_status": elig_status,
                "coverage_pct": tot_pct,
                "coverage_status": tot_status,
            })
        site_with_asset = sum(site_totals.get(s, 0) for s in ASSET_STATES)
        site_no_asset = site_totals.get("no_asset", 0)
        sc, su, sx, sk = (site_totals[s] for s in ("covered", "uncovered", "excluded", "unknown"))
        s_elig_pct, s_elig_status, s_tot_pct, s_tot_status = _dual_coverage(sc, su, sk, sx)
        sites.append({
            "pk": site_pk or None,
            "name": site_names.get(site_pk, "(No Site)"),
            "tenants": tenant_list,
            "total": site_with_asset + site_no_asset,
            "with_asset": site_with_asset,
            "covered": sc,
            "uncovered": su,
            "excluded": sx,
            "unknown": sk,
            "no_asset": site_no_asset,
            "eligible_pct": s_elig_pct,
            "eligible_status": s_elig_status,
            "coverage_pct": s_tot_pct,
            "coverage_status": s_tot_status,
        })

    return {"sites": sites}


# ── Tab: Uncovered Devices ────────────────────────────────────────────────────

def _build_contract_uncovered_report(**filters):
    from netbox_inventory.choices import (
        AssetSupportReasonChoices,
        AssetSupportStateChoices,
    )

    _state_color = {c[0]: c[2] for c in AssetSupportStateChoices.CHOICES}
    _state_label = {c[0]: str(c[1]) for c in AssetSupportStateChoices.CHOICES}
    _reason_color = {c[0]: c[2] for c in AssetSupportReasonChoices.CHOICES}
    _reason_label = {c[0]: str(c[1]) for c in AssetSupportReasonChoices.CHOICES}

    device_qs = _device_qs(**filters).exclude(assigned_asset__support_state="covered")
    rows = list(
        device_qs.order_by("site__name", "tenant__name", "name", "pk")
        .values_list("pk", "name", "site_id", "site__name", "tenant_id", "tenant__name",
                     "device_type_id", "device_type__model", "device_type__manufacturer__name",
                     "assigned_asset__id", "assigned_asset__support_state", "assigned_asset__support_reason")
    )
    contracts = _effective_contracts(device_qs)

    covered_rows: dict = defaultdict(lambda: defaultdict(list))
    no_asset_rows: dict = defaultdict(lambda: defaultdict(list))
    site_names: dict = {}
    tenant_names: dict = {}

    for (pk, name, site_id, site_name, tenant_id, tenant_name, dt_id, model, mfr,
         asset_id, support_state, reason) in rows:
        state = _asset_state(asset_id, support_state)
        site_pk = site_id or 0
        site_names[site_pk] = site_name or "(No Site)"
        tenant_pk = tenant_id or 0
        tenant_names[(site_pk, tenant_pk)] = tenant_name or "(No Tenant)"

        effective = contracts.get(pk)
        assignment = effective[0] if effective else None
        row = {
            "pk": pk,
            "name": name,
            "device_type_pk": dt_id,
            "device_type": _device_type_label(mfr, model),
            "contract_type_label": _CONTRACT_TYPE_LABELS.get(assignment.contract.contract_type) if assignment else None,
            "contract_end_date": assignment._effective_end_date if assignment else None,
        }

        if state == "no_asset":
            no_asset_rows[site_pk][tenant_pk].append(row)
        else:
            row.update({
                "support_state": state,
                "support_state_color": _state_color.get(state, "secondary"),
                "support_state_display": _state_label.get(state, state.capitalize()),
                "support_reason": reason,
                "support_reason_color": _reason_color.get(reason, "secondary") if reason else None,
                "support_reason_display": _reason_label.get(reason, reason.capitalize()) if reason else "—",
            })
            covered_rows[site_pk][tenant_pk].append(row)

    sites = []
    for site_pk in sorted(set(covered_rows) | set(no_asset_rows), key=lambda x: site_names.get(x, "")):
        tenant_pks = set(covered_rows.get(site_pk, {})) | set(no_asset_rows.get(site_pk, {}))
        tenant_list = []
        for tenant_pk in sorted(tenant_pks, key=lambda x: tenant_names.get((site_pk, x), "")):
            devices = covered_rows.get(site_pk, {}).get(tenant_pk, [])
            no_asset = no_asset_rows.get(site_pk, {}).get(tenant_pk, [])
            tenant_list.append({
                "pk": tenant_pk or None,
                "name": tenant_names.get((site_pk, tenant_pk), "(No Tenant)"),
                "devices": devices,
                "no_asset_devices": no_asset,
                "total": len(devices) + len(no_asset),
            })
        sites.append({
            "pk": site_pk or None,
            "name": site_names.get(site_pk, "(No Site)"),
            "tenants": tenant_list,
            "total": sum(t["total"] for t in tenant_list),
        })

    return {"sites": sites}


# ── Tab: By Contract Year ─────────────────────────────────────────────────────

def _join(values):
    return "; ".join(v for v in dict.fromkeys(values) if v)


def _device_year_row(device, assignment, same_contract, lifecycle, today):
    asset = getattr(device, "assigned_asset", None)
    contract = assignment.contract
    dt = device.device_type
    mfr = dt.manufacturer.name if dt and dt.manufacturer else ""
    is_cisco = "cisco" in mfr.lower()
    end_date = assignment._effective_end_date
    eox_date = None
    if lifecycle:
        eox_date = lifecycle.end_of_security if lifecycle.support_basis == "security" else lifecycle.end_of_support
    starts = [a.start_date for a in same_contract if a.start_date]

    return {
        # device
        "pk": device.pk,
        "name": device.name or f"Device {device.pk}",
        "status": device.get_status_display(),
        "site_pk": device.site_id,
        "site": device.site.name if device.site else "",
        "tenant_pk": device.tenant_id,
        "tenant": device.tenant.name if device.tenant else "",
        "role": device.role.name if device.role else "",
        "manufacturer": mfr,
        "device_type_pk": device.device_type_id,
        "model": dt.model if dt else "",
        "device_type": _device_type_label(mfr, dt.model if dt else ""),
        "device_serial": device.serial,
        "is_cisco": is_cisco,
        # asset
        "asset_pk": asset.pk if asset else None,
        "asset_tag": (asset.asset_tag or "") if asset else "",
        "asset_serial": (asset.serial or "") if asset else "",
        "asset_status": asset.get_status_display() if asset else "",
        "support_state": asset.get_support_state_display() if asset and asset.support_state else "",
        "purchase": str(asset.purchase) if asset and asset.purchase_id else "",
        "order": str(asset.order) if asset and asset.order_id else "",
        "vendor_ship_date": asset.vendor_ship_date if asset else None,
        "warranty_start": asset.warranty_start if asset else None,
        "warranty_end": asset.warranty_end if asset else None,
        "planned_decommission_date": asset.planned_decommission_date if asset else None,
        "exclude_from_lifecycle_planning": bool(asset and asset.exclude_from_lifecycle_planning),
        # contract
        "contract_pk": contract.pk,
        "contract_id": contract.contract_id,
        "contract_type": contract.contract_type,
        "contract_type_label": _CONTRACT_TYPE_LABELS.get(contract.contract_type, contract.contract_type),
        "contract_vendor": contract.vendor.name if contract.vendor else "",
        "contract_description": contract.description,
        "contract_status": contract.get_status_display(),
        "contract_start_date": contract.start_date,
        "contract_end_date": contract.end_date,
        "coverage_start_date": min(starts) if starts else contract.start_date,
        "end_date": end_date,
        "expired": bool(end_date and end_date < today),
        "skus": _join(a.sku.sku for a in same_contract if a.sku_id),
        "sku_descriptions": _join(a.sku.description for a in same_contract if a.sku_id),
        "service_levels": _join(a.sku.service_level for a in same_contract if a.sku_id),
        # hardware lifecycle
        "eox_date": eox_date,
        "eox_basis": lifecycle.support_basis if lifecycle else "",
        "end_of_sale": lifecycle.end_of_sale if lifecycle else None,
        "end_of_support": lifecycle.end_of_support if lifecycle else None,
        "end_of_security": lifecycle.end_of_security if lifecycle else None,
    }


# Only the columns _device_year_row() reads: building full Device/Asset instances for
# ~3k devices was ~1.8s of the tab's load time.
_BY_YEAR_DEVICE_FIELDS = (
    "id", "name", "status", "serial", "site_id", "tenant_id", "role_id", "device_type_id",
    "site__name", "tenant__name", "role__name",
    "device_type__model", "device_type__manufacturer__name",
    *(f"assigned_asset__{f}" for f in (
        "id", "asset_tag", "serial", "status", "support_state", "purchase_id", "order_id",
        "vendor_ship_date", "warranty_start", "warranty_end",
        "planned_decommission_date", "exclude_from_lifecycle_planning",
        "purchase__name", "purchase__supplier__name",
        "order__name", "order__purchase__name", "order__purchase__supplier__name",
    )),
)


def _build_contract_by_year_report(contract_scope=CONTRACT_SCOPE_ALC, **filters):
    today = now().date()
    scope_types = _SCOPE_TYPES.get(contract_scope, _SCOPE_TYPES[CONTRACT_SCOPE_ALC])

    device_qs = _device_qs(**filters)
    contracts = _effective_contracts(device_qs, today)
    device_ids = [
        pk for pk, (assignment, _) in contracts.items()
        if assignment._effective_end_date and assignment.contract.contract_type in scope_types
    ]
    devices = list(
        device_qs.filter(pk__in=device_ids).select_related(
            "site", "tenant", "role", "device_type__manufacturer",
            "assigned_asset", "assigned_asset__purchase__supplier", "assigned_asset__order__purchase__supplier",
        ).only(*_BY_YEAR_DEVICE_FIELDS)
    )
    lifecycles = _lifecycle_by_device_type({d.device_type_id for d in devices})

    device_rows_by_year: dict = defaultdict(list)
    contracts_by_year: dict = defaultdict(dict)
    for device in devices:
        assignment, same_contract = contracts[device.pk]
        row = _device_year_row(device, assignment, same_contract, lifecycles.get(device.device_type_id), today)
        year = row["end_date"].year
        device_rows_by_year[year].append(row)

        entry = contracts_by_year[year].setdefault(row["contract_pk"], {
            "contract_pk": row["contract_pk"],
            "contract_id": row["contract_id"],
            "contract_type": row["contract_type"],
            "contract_type_label": row["contract_type_label"],
            "end_date": row["end_date"],
            "device_count": 0,
            "cisco_count": 0,
            "tenant_counts": defaultdict(int),
            "tenant_names": {},
        })
        # Several end dates within one contract and year: show the earliest.
        entry["end_date"] = min(entry["end_date"], row["end_date"])
        entry["device_count"] += 1
        if row["is_cisco"]:
            entry["cisco_count"] += 1
        tenant_pk = row["tenant_pk"] or 0
        entry["tenant_counts"][tenant_pk] += 1
        entry["tenant_names"][tenant_pk] = row["tenant"] or "(No Tenant)"

    years = []
    for year in sorted(contracts_by_year):
        year_status = "danger" if year < today.year else ("warning" if year == today.year else "success")
        alc_total = ea_total = ea_eligible_total = 0
        year_contracts = []
        for info in sorted(contracts_by_year[year].values(), key=lambda c: (c["contract_type"], c["end_date"], c["contract_id"])):
            is_alc = info["contract_type"] == "support-alc"
            is_ea_eligible = is_alc and year < _EA_CUTOFF_YEAR and info["cisco_count"] > 0
            if is_alc:
                alc_total += info["device_count"]
            else:
                ea_total += info["device_count"]
            if is_ea_eligible:
                ea_eligible_total += info["cisco_count"]
            tenants = [
                {"pk": pk or None, "name": info["tenant_names"][pk], "count": count}
                for pk, count in sorted(info["tenant_counts"].items(), key=lambda x: info["tenant_names"][x[0]])
            ]
            year_contracts.append({
                **{k: info[k] for k in ("contract_pk", "contract_id", "contract_type", "contract_type_label",
                                        "end_date", "device_count", "cisco_count")},
                "ea_eligible": is_ea_eligible,
                "ea_eligible_count": info["cisco_count"] if is_ea_eligible else 0,
                "tenants": tenants,
            })

        device_rows = sorted(
            device_rows_by_year[year],
            key=lambda r: (r["end_date"], r["contract_type"], r["contract_id"], r["site"], r["name"]),
        )
        for row in device_rows:
            row["ea_eligible"] = row["contract_type"] == "support-alc" and year < _EA_CUTOFF_YEAR and row["is_cisco"]

        years.append({
            "year": year,
            "year_status": year_status,
            "contracts": year_contracts,
            "devices": device_rows,
            "total": alc_total + ea_total,
            "alc_total": alc_total,
            "ea_total": ea_total,
            "ea_eligible_total": ea_eligible_total,
        })

    return {
        "years": years,
        "ea_cutoff_year": _EA_CUTOFF_YEAR,
        "contract_scope": contract_scope,
        "grand_total": sum(y["total"] for y in years),
        "grand_alc_total": sum(y["alc_total"] for y in years),
        "grand_ea_total": sum(y["ea_total"] for y in years),
        "grand_ea_eligible_total": sum(y["ea_eligible_total"] for y in years),
    }


# ── CSV exports ───────────────────────────────────────────────────────────────

def _contract_by_site_csv(data):
    response, writer = _csv_response("contract_coverage_by_site.csv")
    writer.writerow(["Site", "Tenant", "Total", "Covered", "Uncovered", "Excluded", "Unknown", "No Asset",
                     "Eligible Coverage %", "Total Coverage %"])
    for site in data["sites"]:
        for tenant in site["tenants"]:
            writer.writerow([
                site["name"], tenant["name"],
                tenant["total"], tenant["covered"], tenant["uncovered"],
                tenant["excluded"], tenant["unknown"], tenant["no_asset"],
                tenant["eligible_pct"] if tenant["eligible_pct"] is not None else "",
                tenant["coverage_pct"] if tenant["coverage_pct"] is not None else "",
            ])
    return response


def _contract_uncovered_csv(data):
    response, writer = _csv_response("contract_uncovered_devices.csv")
    writer.writerow(["Site", "Tenant", "Device", "Device Type", "Support State", "Support Reason",
                     "Contract Type", "Contract End Date"])
    for site in data["sites"]:
        for tenant in site["tenants"]:
            for device in tenant["devices"]:
                writer.writerow([
                    site["name"], tenant["name"],
                    device["name"], device["device_type"],
                    device["support_state_display"], device["support_reason_display"],
                    device["contract_type_label"] or "",
                    device["contract_end_date"] or "",
                ])
            for device in tenant["no_asset_devices"]:
                writer.writerow([
                    site["name"], tenant["name"],
                    device["name"], device["device_type"],
                    "No Asset Linked", "",
                    device["contract_type_label"] or "",
                    device["contract_end_date"] or "",
                ])
    return response


def _contract_by_year_csv(data):
    response, writer = _csv_response("contract_expiry_by_year.csv")
    writer.writerow(["Year", "Contract ID", "Type", "End Date", "Devices", "Cisco Devices", "EA Eligible",
                     "Tenant", "Tenant Count"])
    for year_data in data["years"]:
        for contract in year_data["contracts"]:
            for tenant in contract["tenants"]:
                writer.writerow([
                    year_data["year"], contract["contract_id"], contract["contract_type_label"],
                    contract["end_date"], contract["device_count"], contract["cisco_count"],
                    "Yes" if contract["ea_eligible"] else "No",
                    tenant["name"], tenant["count"],
                ])
    return response


# (header, row key) — one row per device, for offline analysis.
_DEVICE_DETAIL_COLUMNS = (
    ("Expiry Year", None),
    ("Coverage End Date", "end_date"),
    ("Expired", "expired"),
    ("Contract ID", "contract_id"),
    ("Contract Type", "contract_type_label"),
    ("Contract Vendor", "contract_vendor"),
    ("Contract Description", "contract_description"),
    ("Contract Status", "contract_status"),
    ("Contract Start Date", "contract_start_date"),
    ("Contract End Date", "contract_end_date"),
    ("Coverage Start Date", "coverage_start_date"),
    ("SKUs", "skus"),
    ("SKU Descriptions", "sku_descriptions"),
    ("Service Levels", "service_levels"),
    ("EA Eligible", "ea_eligible"),
    ("Device", "name"),
    ("Device ID", "pk"),
    ("Device Status", "status"),
    ("Site", "site"),
    ("Tenant", "tenant"),
    ("Role", "role"),
    ("Manufacturer", "manufacturer"),
    ("Model", "model"),
    ("Device Serial", "device_serial"),
    ("Asset ID", "asset_pk"),
    ("Asset Tag", "asset_tag"),
    ("Asset Serial", "asset_serial"),
    ("Asset Status", "asset_status"),
    ("Support State", "support_state"),
    ("Purchase", "purchase"),
    ("Order", "order"),
    ("Vendor Ship Date", "vendor_ship_date"),
    ("Warranty Start", "warranty_start"),
    ("Warranty End", "warranty_end"),
    ("Planned Decommission Date", "planned_decommission_date"),
    ("Excluded From Lifecycle Planning", "exclude_from_lifecycle_planning"),
    ("EoX Date (tracked)", "eox_date"),
    ("EoX Basis", "eox_basis"),
    ("End of Sale", "end_of_sale"),
    ("End of Support", "end_of_support"),
    ("End of Security", "end_of_security"),
)


def _csv_value(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return value


def _contract_by_year_devices_csv(data):
    scope = data.get("contract_scope", CONTRACT_SCOPE_ALC)
    response, writer = _csv_response(f"contract_expiry_devices_{scope}.csv")
    writer.writerow([header for header, _ in _DEVICE_DETAIL_COLUMNS])
    for year_data in data["years"]:
        for row in year_data["devices"]:
            writer.writerow([
                year_data["year"] if key is None else _csv_value(row[key])
                for _, key in _DEVICE_DETAIL_COLUMNS
            ])
    return response


_CONTRACT_REPORT_CONFIG = {
    "by_site":   ("By Site",           _build_contract_by_site_report,   _contract_by_site_csv),
    "uncovered": ("Uncovered Devices", _build_contract_uncovered_report, _contract_uncovered_csv),
    "by_year":   ("By Contract Year",  _build_contract_by_year_report,   _contract_by_year_csv),
}


class ContractCoverageReportView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "dcim.view_device"
    template_name = "netbox_insights/contract_coverage_report.html"

    def get(self, request):
        from ..forms.reports import ContractCoverageFilterForm

        report_key = request.GET.get("report", "by_site")
        if report_key not in _CONTRACT_REPORT_CONFIG:
            report_key = "by_site"

        form = ContractCoverageFilterForm(request.GET or None)
        submitted = "submitted" in request.GET

        filters = {}
        contract_scope = CONTRACT_SCOPE_ALC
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
            contract_scope = form.cleaned_data.get("contract_scope") or CONTRACT_SCOPE_ALC
        else:
            filters["active_only"] = True

        label, builder, csv_func = _CONTRACT_REPORT_CONFIG[report_key]
        if report_key == "by_year":
            filters["contract_scope"] = contract_scope
        data = builder(**filters) if submitted else {}

        if submitted and request.GET.get("format") == "csv":
            if report_key == "by_year" and request.GET.get("detail") == "devices":
                return _contract_by_year_devices_csv(data)
            return csv_func(data)

        tab_urls = {}
        for key in _CONTRACT_REPORT_CONFIG:
            params = request.GET.copy()
            params["report"] = key
            params.pop("format", None)
            params.pop("detail", None)
            tab_urls[key] = "?" + params.urlencode()

        csv_params = request.GET.copy()
        csv_params.pop("detail", None)
        csv_params["format"] = "csv"
        csv_url = "?" + csv_params.urlencode()
        csv_params["detail"] = "devices"
        device_csv_url = "?" + csv_params.urlencode()

        return render(request, self.template_name, {
            **data,
            "form": form,
            "active_only": filters["active_only"],
            "contract_scope": contract_scope,
            "report_key": report_key,
            "report_label": label,
            "tab_urls": tab_urls,
            "csv_url": csv_url,
            "device_csv_url": device_csv_url,
            "submitted": submitted,
            "selected_tenant_ids": filters.get("tenant_ids", []),
            "selected_device_type_ids": filters.get("device_type_ids", []),
        })
