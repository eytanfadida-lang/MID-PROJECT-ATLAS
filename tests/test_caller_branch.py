import types

import pandas as pd

from atlas.integrations.arbox import client as arbox_client
from atlas.integrations.whatsapp import customer_assistant as ca


def _repos(member=None, leads=None):
    return types.SimpleNamespace(
        arbox_member_cache=types.SimpleNamespace(get_details_by_phone=lambda phone: member),
        appointments=types.SimpleNamespace(get_by_phone=lambda phone: pd.DataFrame()),
        leads=types.SimpleNamespace(get_by_phone=lambda phone: pd.DataFrame(leads or [])),
    )


def _member(active, location_id=856, end="2023-05-31"):
    return {"first_name": "דנה", "last_name": "כהן", "active": active, "location_id": location_id,
            "membership_end_date": end}


def test_former_member_gets_branch_and_end_date(monkeypatch):
    monkeypatch.setattr(arbox_client, "load_location_branch_map", lambda: {})
    status = ca._resolve_caller_status(_repos(_member(False)), "0500000000")
    assert "לקוחה לשעבר בשם דנה כהן" in status
    assert "2023-05-31" in status
    assert "הסניף שבו היא רשומה אצלנו: קרית מוצקין" in status


def test_active_member_branch_from_map_file(monkeypatch):
    monkeypatch.setattr(arbox_client, "load_location_branch_map", lambda: {"857": "טירת כרמל"})
    status = ca._resolve_caller_status(_repos(_member(True, 857, "2036-01-01")), "0500000000")
    assert status.startswith("לקוחה עם מנוי פעיל")
    assert "טירת כרמל" in status


def test_unknown_location_and_far_future_end_are_omitted(monkeypatch):
    monkeypatch.setattr(arbox_client, "load_location_branch_map", lambda: {})
    status = ca._resolve_caller_status(_repos(_member(False, None, "2036-01-01")), "0500000000")
    assert "סניף" not in status
    assert "2036" not in status


def test_lead_branch_is_mentioned(monkeypatch):
    status = ca._resolve_caller_status(_repos(leads=[{"full_name": "נועה", "branch": "טירת כרמל"}]), "0500000000")
    assert "פנתה בעבר בשם נועה" in status
    assert "הסניף שציינה כשפנתה: טירת כרמל" in status
