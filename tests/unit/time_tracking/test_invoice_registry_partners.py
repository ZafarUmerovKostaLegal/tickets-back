from __future__ import annotations

from support.service_path import ensure_service_in_path


def _partner(project_ids, partners_by_project, initials, names=None):
    ensure_service_in_path("time_tracking")
    from infrastructure.repository_invoice_registry import registry_sheet_partner

    return registry_sheet_partner(
        project_ids,
        partners_by_project=partners_by_project,
        initials_by_user=initials,
        names_by_user=names,
    )


def test_single_project_partner():
    assert _partner(["p1"], {"p1": [7]}, {7: "VBG"}) == "VBG"


def test_all_project_partners_are_listed_once():
    assert _partner(["p1"], {"p1": [7, 8, 7]}, {7: "VBG", 8: "SHMYU"}) == "VBG, SHMYU"


def test_no_project_partners_gives_empty_cell():
    assert _partner(["p1"], {"p1": []}, {}) == ""
    assert _partner([], {}, {}) == ""


def test_test_accounts_are_never_shown():
    assert _partner(["p1"], {"p1": [5, 7]}, {5: "TEST", 7: "NFH"}) == "NFH"
    assert _partner(["p1"], {"p1": [5]}, {5: "TestAcc"}) == ""


def test_initials_from_name_when_profile_has_none():
    assert _partner(["p1"], {"p1": [7]}, {}, {7: ("Ivan Petrov", "ip@x.com")}) == "IP"


def test_invoice_project_wins_over_line_projects():
    ensure_service_in_path("time_tracking")
    from infrastructure.repository_invoice_registry import invoice_partner_project_ids

    assert invoice_partner_project_ids("p1", ["p2", "p3"]) == ["p1"]
    assert invoice_partner_project_ids(None, ["p2", "p3", "p2"]) == ["p2", "p3"]
    assert invoice_partner_project_ids("  ", []) == []


def _shares(partner_ids, lines, teams):
    ensure_service_in_path("time_tracking")
    from infrastructure.repository_invoice_registry import partner_work_shares

    return {pid: round(share, 4) for pid, share in partner_work_shares(partner_ids, lines, teams).items()}


def test_invoice_is_split_by_the_work_of_each_partner_team():
    teams = {1: {11, 12}, 2: {21}, 3: {31}}
    lines = [(11, 500.0), (12, 200.0), (21, 150.0), (3, 150.0)]
    assert _shares([1, 2, 3], lines, teams) == {1: 0.7, 2: 0.15, 3: 0.15}


def test_work_outside_the_partner_teams_does_not_move_the_shares():
    assert _shares([1, 2], [(11, 300.0), (2, 100.0), (99, 1000.0)], {1: {11}}) == {1: 0.75, 2: 0.25}


def test_member_of_two_partner_teams_is_split_between_them():
    assert _shares([1, 2], [(50, 100.0)], {1: {50}, 2: {50}}) == {1: 0.5, 2: 0.5}


def test_without_team_work_the_invoice_is_split_equally():
    assert _shares([1, 2, 3], [], {}) == {1: 0.3333, 2: 0.3333, 3: 0.3333}
    assert _shares([], [(1, 10.0)], {}) == {}


def test_shares_are_written_by_partner_code():
    ensure_service_in_path("time_tracking")
    from infrastructure.repository_invoice_registry import registry_partner_shares

    initials = {1: "AAA", 2: "NFH", 3: "TEST", 4: "SHMYU"}
    assert registry_partner_shares({1: 0.7, 2: 0.15, 4: 0.15}, initials) == "AAA=0.700000;NFH=0.150000;SHMYU=0.150000"
    assert registry_partner_shares({1: 0.5, 3: 0.25, 2: 0.25}, initials) == "AAA=0.666667;NFH=0.333333"
    assert registry_partner_shares({1: 0.5, 3: 0.5}, initials) == ""


def test_system_registry_row_carries_partner_shares(tmp_path, monkeypatch):
    import asyncio
    from datetime import date
    from decimal import Decimal

    ensure_service_in_path("time_tracking")
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import application.project_partner_users as partner_users
    import application.user_initials as user_initials
    from application.invoice_service import _now_utc
    from infrastructure.models import (
        TimeEntryModel,
        TimeManagerClientModel,
        TimeTrackingTeamMemberModel,
        TimeTrackingTeamModel,
    )
    from infrastructure.models_invoices import InvoiceLineItemModel, InvoiceModel
    from infrastructure.repository_invoice_registry import InvoiceRegistryRepository

    async def partners(_session, _access, project_ids, authorization=None, billing=False):
        assert billing is True
        return {pid: [1, 2, 3] for pid in project_ids}

    async def initials(user_ids):
        return {1: "AAA", 2: "NFH", 3: "SHMYU"}

    monkeypatch.setattr(partner_users, "list_partner_auth_user_ids_by_projects", partners)
    monkeypatch.setattr(user_initials, "fetch_auth_initials_by_user_id", initials)

    async def scenario():
        engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'reg.db').as_posix()}")
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: InvoiceModel.metadata.create_all(c))
        now = _now_utc()
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            s.add(TimeManagerClientModel(id="c1", name="ADB", created_at=now))
            s.add_all([
                TimeTrackingTeamModel(id="t1", name="A", partner_auth_user_id=1, is_archived=False, created_at=now),
                TimeTrackingTeamModel(id="t2", name="N", partner_auth_user_id=2, is_archived=False, created_at=now),
                TimeTrackingTeamModel(id="t9", name="Old", partner_auth_user_id=3, is_archived=True, created_at=now),
            ])
            await s.flush()
            s.add_all([
                TimeTrackingTeamMemberModel(team_id="t1", auth_user_id=11),
                TimeTrackingTeamMemberModel(team_id="t2", auth_user_id=21),
                TimeTrackingTeamMemberModel(team_id="t9", auth_user_id=11),
            ])
            s.add(InvoiceModel(
                id="i1", client_id="c1", project_id="p1", invoice_number="KL-1", issue_date=date(2026, 12, 3),
                due_date=date(2099, 2, 1), currency="USD", status="sent", total_amount=Decimal("1000"),
                amount_paid=Decimal(0), created_at=now,
            ))
            await s.flush()
            for n, (author, total) in enumerate([(11, "700"), (21, "150"), (3, "150"), (77, "500")]):
                s.add(TimeEntryModel(
                    id=f"e{n}", auth_user_id=author, work_date=date(2026, 12, 1), duration_seconds=3600,
                    hours=Decimal(1), rounded_hours=Decimal(1), is_billable=True, project_id="p1",
                    created_at=now, updated_at=now,
                ))
                s.add(InvoiceLineItemModel(
                    id=f"l{n}", invoice_id="i1", sort_order=n, line_kind="time", description="work",
                    quantity=Decimal(1), unit_amount=Decimal(total), line_total=Decimal(total), time_entry_id=f"e{n}",
                ))
            await s.commit()
            row = (await InvoiceRegistryRepository(s).list_system_invoice_rows_2026())[0]
            assert row["partner"] == "AAA, NFH, SHMYU"
            assert row["partnerShares"] == "AAA=0.700000;NFH=0.150000;SHMYU=0.150000"
        await engine.dispose()

    asyncio.run(scenario())


def test_main_admin_is_not_an_invoice_partner_but_still_signs_reports():
    ensure_service_in_path("time_tracking")
    from application.project_partner_requirement import user_is_billing_partner, user_satisfies_partner_rule
    from backend_common.org_access import MAIN_ADMIN_ROLE

    assert user_satisfies_partner_rule(None, "Head of IT", MAIN_ADMIN_ROLE) is True
    assert user_is_billing_partner(None, "Head of IT", MAIN_ADMIN_ROLE) is False
    assert user_is_billing_partner(None, None, MAIN_ADMIN_ROLE) is False
    assert user_is_billing_partner("Managing Partner", None, MAIN_ADMIN_ROLE) is True
    assert user_is_billing_partner(None, "Партнёр", "Сотрудник") is True
    assert user_is_billing_partner(None, None, "Партнёр") is True
    assert user_is_billing_partner(None, "Юрист", "Сотрудник") is False


def test_registry_partners_leave_the_main_admin_out(monkeypatch):
    import asyncio

    ensure_service_in_path("time_tracking")
    import application.project_partner_users as partner_users
    from backend_common.org_access import MAIN_ADMIN_ROLE

    class Access:
        async def list_access_by_project_ids(self, pids):
            return {pid: [1, 9] for pid in pids}

    class Result:
        def all(self):
            return [(1, "Partner"), (9, None)]

    class Session:
        async def execute(self, _stmt):
            return Result()

    async def hints(_authorization):
        return {9: {"position": "Head of IT", "role": MAIN_ADMIN_ROLE}}

    monkeypatch.setattr(partner_users, "fetch_auth_user_partner_hints_by_id", hints)
    monkeypatch.setattr(partner_users, "get_partners_by_projects", lambda *_a: None)
    monkeypatch.setattr(partner_users, "set_partners_by_projects", lambda *_a: None)

    async def run(billing):
        return await partner_users.list_partner_auth_user_ids_by_projects(
            Session(), Access(), ["p1"], authorization="Bearer x", billing=billing,
        )

    assert asyncio.run(run(False)) == {"p1": [1, 9]}
    assert asyncio.run(run(True)) == {"p1": [1]}
