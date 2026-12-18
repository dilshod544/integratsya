"""Role matrix: each role sees only its own modules; unmapped paths are denied."""
from __future__ import annotations

import pytest

from api.core import auth


def _user(*pages: str, admin: bool = False) -> dict:
    return {"is_admin": admin, "pages": list(pages)}


CASHIER = _user("hr_cashiers")
TREASURY = _user("treasury")
MAP_ONLY = _user("atm_map")
MAP_BRANCHES = _user("map_branches")


@pytest.mark.parametrize("path", [
    "/dashboard/cashiers.html",
    "/dashboard/cashier-detail.html",
    "/dashboard/bxm-analytics.html",
    "/api/cashiers/analytics",
    "/api/cashiers/analytics/export",
    "/api/cashiers/12",
    "/dashboard/index.html",
    "/",
    "/dashboard/js/cashiers.js",
])
def test_cashier_role_allowed(path):
    assert auth.user_can_access(CASHIER, path)


@pytest.mark.parametrize("path", [
    "/dashboard/map.html",
    "/dashboard/analytics.html",
    "/dashboard/branch-cash.html",
    "/dashboard/incassation-plan.html",
    "/dashboard/import-cashiers.html",
    "/dashboard/import-branch-balances.html",
    "/dashboard/admin.html",
    "/admin/index.html",
    "/api/atms",
    "/api/branch-ledger/analytics",
    "/api/branch-balances",
    "/api/branches/balances",
    "/api/branch-ledger/imports",
    "/api/cashiers/imports",
    "/api/cashiers/import",
    "/api/data-console/tables",
    "/api/unknown-endpoint",
    "/dashboard/unknown.html",
])
def test_cashier_role_denied(path):
    assert not auth.user_can_access(CASHIER, path)


def test_treasury_cannot_read_cashier_or_map_data():
    assert auth.user_can_access(TREASURY, "/api/branch-ledger/analytics")
    assert auth.user_can_access(TREASURY, "/api/branch-cash/limits")
    assert not auth.user_can_access(TREASURY, "/api/cashiers/analytics")
    assert not auth.user_can_access(TREASURY, "/api/atms")


def test_map_role_cannot_read_treasury_balances_via_prefix_overlap():
    # /api/branches is map_branches; /api/branches/balances is import_branch_balances.
    assert auth.user_can_access(MAP_BRANCHES, "/api/branches")
    assert not auth.user_can_access(MAP_BRANCHES, "/api/branches/balances")
    assert not auth.user_can_access(MAP_BRANCHES, "/api/branches/import")


def test_atm_map_cannot_read_atm_import_lists():
    assert auth.user_can_access(MAP_ONLY, "/api/atms")
    assert not auth.user_can_access(MAP_ONLY, "/api/atms/import")


@pytest.mark.parametrize("raw", [
    "/DASHBOARD/CASHIERS.HTML",
    "/dashboard//cashiers.html",
    "/dashboard/./cashiers.html",
    "/dashboard/cashiers.html/",
])
def test_path_variants_normalize_to_same_decision(raw):
    assert auth.user_can_access(CASHIER, raw)


@pytest.mark.parametrize("raw", [
    "/DASHBOARD/MAP.HTML",
    "/dashboard//map.html",
])
def test_path_variants_do_not_bypass_denial(raw):
    assert not auth.user_can_access(CASHIER, raw)


def test_admin_sees_everything():
    admin = _user(admin=True)
    assert auth.user_can_access(admin, "/dashboard/map.html")
    assert auth.user_can_access(admin, "/api/cashiers/import")
