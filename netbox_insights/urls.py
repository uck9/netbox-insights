from django.urls import path
from netbox.views.generic import ObjectChangeLogView


from . import models, views


urlpatterns = (
     path('devices/', views.DeviceInsightsListView.as_view(), name='deviceinsight_list'),
     path('reports/eox/', views.EoXReportView.as_view(), name='eox_report'),
     path('reports/contract-coverage/', views.ContractCoverageReportView.as_view(), name='contract_coverage_report'),
     path('reports/asset-eox/', views.AssetEoXReportView.as_view(), name='asset_eox_report'),
     path('reports/asset-coverage/', views.AssetContractCoverageReportView.as_view(), name='asset_contract_coverage_report'),
     path('reports/installed-at-mismatch/', views.InstalledAtMismatchReportView.as_view(), name='installed_at_mismatch_report'),
     path('reports/license-budget/', views.LicenseBudgetReportView.as_view(), name='license_budget_report'),
     path('reports/hardware-budget/', views.HardwareReplacementBudgetReportView.as_view(), name='hardware_budget_report'),
     path('reports/data-validation/', views.DataValidationReportView.as_view(), name='data_validation_report'),
     path('reports/asset-id-compliance/', views.AssetIdComplianceReportView.as_view(), name='asset_id_compliance_report'),
     path('reports/to-be-located/', views.ToBeLocatedReportView.as_view(), name='to_be_located_report'),
     path('reports/planned-decommission/', views.PlannedDecommissionReportView.as_view(), name='planned_decommission_report'),
     path('reports/assets-by-manufacturer/', views.AssetsByManufacturerReportView.as_view(), name='assets_by_manufacturer_report'),
     path('reports/support-status/', views.SupportStatusReportView.as_view(), name='support_status_report'),
     # Legacy individual report URLs kept for backwards compatibility
     path('reports/eox-summary/', views.EoXSummaryReportView.as_view(), name='eox_summary_report'),
     path('reports/eox-by-device-type/', views.EoXByDeviceTypeReportView.as_view(), name='eox_by_device_type_report'),
     path('reports/eox-by-tenant/', views.EoXByTenantReportView.as_view(), name='eox_by_tenant_report'),
     path('reports/eox-by-year/', views.EoXByYearReportView.as_view(), name='eox_by_year_report'),
)
