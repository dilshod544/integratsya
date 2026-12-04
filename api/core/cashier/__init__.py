"""Cashier Analytics package root."""
from __future__ import annotations

from .analytics import (
    _enrich,
    cashier_analytics,
    cashier_detail,
    cashier_role,
    export_cashier_analytics_xlsx,
)
from .helpers import (
    BACK_GROUPS,
    BACK_KEYWORDS,
    EXCLUDED_GROUPS,
    FRONT_GROUPS,
    FRONT_KEYWORDS,
    SUMMARY_KEYWORDS,
    clean_branch_name,
    detect_period,
    normalize_period,
    norm,
    num,
    parse_hr_status,
    sval,
)
from .parsers import (
    _build_op_column_map,
    _classify_op_group,
    _find_header_rows,
    parse_cashiers_xlsx,
)
from .repository import (
    delete_cashier_import,
    get_cashier_import,
    list_cashier_imports,
    save_cashier_import,
)

__all__ = [
    # Helpers
    "clean_branch_name",
    "norm",
    "num",
    "sval",
    "BACK_KEYWORDS",
    "FRONT_KEYWORDS",
    "SUMMARY_KEYWORDS",
    "BACK_GROUPS",
    "FRONT_GROUPS",
    "EXCLUDED_GROUPS",
    "parse_hr_status",
    "detect_period",
    "normalize_period",
    # Repository
    "save_cashier_import",
    "list_cashier_imports",
    "get_cashier_import",
    "delete_cashier_import",
    # Parsers
    "_classify_op_group",
    "_find_header_rows",
    "_build_op_column_map",
    "parse_cashiers_xlsx",
    # Analytics
    "cashier_role",
    "_enrich",
    "cashier_analytics",
    "cashier_detail",
    "export_cashier_analytics_xlsx",
]
