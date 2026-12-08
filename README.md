# NetBox Insights Plugin

NetBox plugin for Insights.


* Free software: MIT
* Documentation: https://uck9.github.io/netbox-insights/


## Features

This plugin has been written to expose centralised data insights from NetBox.  It's a partner plugin for other plugins.

Other Plugins Requires
* Netbox-Inventory-Lifecycle

## Compatibility

| NetBox Version | Plugin Version |
|----------------|----------------|
|     4.5.*      |      0.1.0     |
|   4.6, 4.7     |      0.2.1     |

## Installing

For adding to a NetBox Docker setup see
[the general instructions for using netbox-docker with plugins](https://github.com/netbox-community/netbox-docker/wiki/Using-Netbox-Plugins).

This plugin is not published to PyPI; install it from GitHub, pinned to a release tag:

```bash
pip install git+https://github.com/uck9/netbox-insights.git@v0.2.1
```

or by adding to your `local_requirements.txt` or `plugin_requirements.txt` (netbox-docker):

```bash
git+https://github.com/uck9/netbox-insights.git@v0.2.1
```

Enable the plugin in `/opt/netbox/netbox/netbox/configuration.py`,
 or if you use netbox-docker, your `/configuration/plugins.py` file :

```python
PLUGINS = [
    'netbox_insights'
]

PLUGINS_CONFIG = {
    "netbox-insights": {},
}
```

## Configuration

`PLUGINS_CONFIG["netbox_insights"]` supports:

- **`device_cf_whitelist`** (list of custom field names): whitelists device custom fields to surface under the `custom_fields` key of the device insights API/table, e.g. `['backup_system', 'backup_notes']`. Callers can also override the set per-request with a `?cf=name1,name2` query param.

- **`compliance_measures`** (list of objects): surfaces `netbox_compliance` measures under the `compliance_fields` key of the device insights API, with a built-in fallback to a legacy custom field for devices that haven't been migrated onto the compliance plugin yet. Each entry:

  ```python
  {
      'measure': 'firmware-version',       # ComplianceMeasure.slug to surface
      'fallback_cf': 'sw_status',          # legacy CF holding the value_map key, read only
                                            # when the device has no assigned/posted result yet
      'fallback_detail_cfs': {'running': 'sw_version'},  # optional, maps value_map "details"
                                                            # keys to legacy CFs
  }
  ```

  For a given device, the measure's real `ComplianceResult` is used once the device is assigned the measure (via `PackageAssignment`/`MeasureAssignment`) and has a posted result; until then, `fallback_cf` (and `fallback_detail_cfs`) are read instead and reinterpreted through the same measure's `value_map`, so the shape of the response is identical regardless of source. Each entry in the response includes `"source": "compliance"` or `"source": "custom_field"` so migration progress can be tracked. Once a measure has full compliance coverage, drop its `fallback_cf` (or the whole entry) — the legacy custom field is never read again after that.

  `netbox_compliance` is an optional dependency of this integration only: if it isn't installed, or is installed but not listed in `PLUGINS`, `compliance_fields` is simply omitted from the API response rather than raising an error — the rest of netbox-insights is unaffected.

- **`asset_id_standard_regex`**, **`asset_id_pending_prefix`**, **`asset_id_legacy_prefixes`**: govern how the Asset ID Compliance report (`reports/asset-id-compliance/`) classifies `Asset.asset_tag` values — these encode your org's own asset-tag naming convention, not a netbox-insights default, so override them to match yours. Defaults:

  ```python
  {
      'asset_id_standard_regex': r'^W\d{7}$',        # fully-compliant tag format
      'asset_id_pending_prefix': 'W-',                # placeholder tag awaiting a real ID
      'asset_id_legacy_prefixes': ('AL', 'PET', 'AI'), # prefixes grandfathered in as compliant
  }
  ```

- **`support_status`** (object): configures the Supported / Unsupported report (`reports/support-status/`), which draws two pie charts — overall supported/unsupported split, and a breakdown of *why* unsupported devices are unsupported — scoped by the same filters as the Device Insights list. Reads plain device custom fields (no `netbox_compliance` dependency). Defaults:

  ```python
  {
      'status_cf': 'device_health_status',      # select CF: drives the main pie
      'detail_cf': 'device_health_detail',      # select CF: drives the unsupported breakdown pie
      'supported_values': ['supported'],        # raw CF values counted as "supported"
      'unsupported_values': ['unsupported'],    # raw CF values counted as "unsupported"
  }
  ```

  Devices whose `status_cf` value is blank or isn't in either list are counted separately as "No Status Set" so the totals always reconcile with the filtered device count. Choice labels/colors for the breakdown pie are read from the `detail_cf` custom field's choice set when available.

## Credits

Based on the NetBox plugin tutorial:

- [demo repository](https://github.com/netbox-community/netbox-plugin-demo)
- [tutorial](https://github.com/netbox-community/netbox-plugin-tutorial)

This package was created with [Cookiecutter](https://github.com/audreyr/cookiecutter) and the [`netbox-community/cookiecutter-netbox-plugin`](https://github.com/netbox-community/cookiecutter-netbox-plugin) project template.
