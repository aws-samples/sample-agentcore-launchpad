"""Accounts in the administrator inbox: who has to be handled, and what is only a note.

Accounts about to expire are one thing to handle, however many they are; expired ones are a
note. Both follow what signing in really answers (`users.is_expired`), and the accounts page's
`status=expiring` filter and its "expiring soon" card speak of exactly the accounts the inbox
counted. How many days that is, `users.EXPIRY_NOTICE_DAYS` alone says.
"""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.models.ledger import User
from app.services import users as users_service
from tests import test_visibility as tv
from tests.test_visibility import _set_role

app, admin, ada, bob = tv.app, tv.admin, tv.ada, tv.bob

PASSWORD = "sufficient-pass"
# enough for the requests of one test; the exact edges are read with an explicit `now`
MINUTE = timedelta(minutes=1)
NOTICE = timedelta(days=3)  # the owner's decision, 2027-01
HASH = users_service.hash_password(PASSWORD)


def _account(name: str, expires: timedelta | None, **kw) -> str:
    """An account whose validity ends `expires` from now."""
    at = None if expires is None else datetime.now(UTC) + expires
    with SessionLocal() as db:
        user = User(username=name, username_key=name, email=f"{name}@acme-corp.com",
                    password_hash=HASH, expires_at=at,
                    **{"role": "member", "status": "active", "created_by": "t", **kw})
        db.add(user)
        db.commit()
        return user.id


def _inbox(client) -> tuple[dict, int]:
    body = client.get("/api/inbox").json()
    return {item["key"]: item for item in body["items"]}, body["total"]


def _listed(client, status: str) -> list[str]:
    body = client.get("/api/users", params={"status": status, "limit": 200}).json()
    assert body["total"] == len(body["items"])
    return [row["username"] for row in body["items"]]


@pytest.fixture
def quiet(admin):
    """The total before any account: whatever else the seeded ledger says."""
    return _inbox(admin)[1]


def _card(client) -> int:
    return client.get("/api/users/stats").json()["expiring_soon"]


def test_a_large_installation_120_expired_2_about_to_and_5_later_this_week(admin, quiet):
    for i in range(120):
        _account(f"old-{i:03}", -timedelta(days=i, hours=1))
    for i in range(2):  # created latest-expiring first
        _account(f"soon-{1 - i}", timedelta(days=3 - i) - MINUTE)
    for i in range(5):
        _account(f"week-{i}", timedelta(days=3, hours=1 + 19 * i))
    for i in range(45):
        _account(f"ok-{i:02}", timedelta(days=30 + i))
    items, total = _inbox(admin)

    soon = items["accounts_expiring"]
    assert (soon["count"], soon["severity"], soon["as_one"]) == (2, "warn", True)
    assert soon["sample"] == ["soon-0", "soon-1"]
    assert soon["to"] == "/v2/users?status=expiring"
    assert total == quiet + 1  # one thing to handle, not two and not 127

    gone = items["accounts_expired"]
    assert (gone["count"], gone["severity"]) == (120, "info")
    assert gone["to"] == "/v2/users?status=expired"
    assert len(_listed(admin, "expired")) == 120
    assert _listed(admin, "expiring") == ["soon-0", "soon-1"]
    assert _card(admin) == 2


def test_the_sample_is_the_soonest_five(admin):
    for i in range(7):
        _account(f"soon-{6 - i}", timedelta(hours=10 * (7 - i)))
    item = _inbox(admin)[0]["accounts_expiring"]
    assert (item["count"], item["sample"]) == (7, [f"soon-{i}" for i in range(5)])
    assert _card(admin) == len(_listed(admin, "expiring")) == 7


def test_the_pages_say_the_days_the_backend_counts():
    """The number is written into the sentences; this is what keeps it the same one."""
    assert users_service.EXPIRY_NOTICE == timedelta(days=users_service.EXPIRY_NOTICE_DAYS) == NOTICE
    locales = Path(__file__).resolve().parents[2] / "frontend" / "src" / "locales"
    for lang in ("en", "zh-CN"):
        text = json.loads((locales / lang / "common.json").read_text(encoding="utf-8"))
        item = text["v2"]["inbox"]["item"]
        for said in (item["accounts_expiring_one"], item["accounts_expiring_other"],
                     text["v2"]["users"]["state"]["expiring"],
                     text["usersPage"]["stats"]["expiringSoonFoot"]):
            assert re.findall(r"\d+", said) == [str(users_service.EXPIRY_NOTICE_DAYS)], said


def test_expired_accounts_alone_are_nothing_to_handle(admin, quiet):
    _account("old", -MINUTE)
    items, total = _inbox(admin)
    assert items["accounts_expired"]["count"] == 1
    assert "accounts_expiring" not in items
    assert total == quiet


def test_no_account_is_about_to_expire(admin, quiet):
    _account("fine", NOTICE + MINUTE)
    items, total = _inbox(admin)
    assert not {"accounts_expired", "accounts_expiring"} & set(items)
    assert total == quiet
    assert _listed(admin, "expiring") == []


@pytest.mark.parametrize(
    ("expires", "state"),
    [
        (timedelta(0), "expired"),  # the very moment: signing in is refused from here on
        (-timedelta(microseconds=1), "expired"),
        (timedelta(microseconds=1), "expiring"),
        (NOTICE, "expiring"),  # exactly three days
        (NOTICE + timedelta(microseconds=1), None),
        (None, None),  # never expires
    ],
)
def test_the_edges(expires, state):
    now = datetime(2027, 1, 2, 12, tzinfo=UTC)
    user = User(username="u", status="active", expires_at=expires and now + expires)
    if expires == timedelta(0):
        user.expires_at = now
    expired, expiring = users_service.expiry_attention([user], now)
    assert (bool(expired), bool(expiring)) == (state == "expired", state == "expiring")
    assert users_service.is_expired(user, now) is (state == "expired")
    assert users_service.expires_soon(user, now) is (state == "expiring")


def test_the_time_zone_of_a_stored_expiry_does_not_matter():
    """SQLite answers naive UTC; another database answers an offset."""
    now = datetime(2027, 1, 2, 12, tzinfo=UTC)
    naive = User(username="naive", status="active", expires_at=datetime(2027, 1, 2, 12, 1))
    from datetime import timezone

    beijing = timezone(timedelta(hours=8))
    offset = User(username="offset", status="active",
                  expires_at=datetime(2027, 1, 2, 19, 59, tzinfo=beijing))  # 11:59 UTC
    expired, expiring = users_service.expiry_attention([naive, offset], now)
    assert ([u.username for u in expired], [u.username for u in expiring]) == (["offset"],
                                                                              ["naive"])


@pytest.mark.parametrize("status", ["disabled", "pending"])
def test_a_disabled_or_pending_account_is_not_about_to_expire(admin, status):
    _account("a", -MINUTE, status=status)
    _account("b", timedelta(days=1), status=status)
    assert not {"accounts_expired", "accounts_expiring"} & set(_inbox(admin)[0])
    assert _listed(admin, "expiring") == []
    assert _card(admin) == 0


def test_a_deleted_account_is_gone(admin):
    user_id = _account("a", timedelta(days=1))
    assert _inbox(admin)[0]["accounts_expiring"]["count"] == 1
    assert admin.delete(f"/api/users/{user_id}").status_code == 200
    assert "accounts_expiring" not in _inbox(admin)[0]


def test_an_administrator_s_account_expires_like_any_other(admin):
    """Signing in refuses an expired administrator too; the built-in one has no expiry."""
    _account("root-old", -MINUTE, role="admin")
    _account("root-soon", timedelta(days=1), role="admin")
    items, _ = _inbox(admin)
    assert items["accounts_expired"]["count"] == 1
    assert items["accounts_expiring"]["sample"] == ["root-soon"]
    with SessionLocal() as db, pytest.raises(AppError) as refused:
        users_service.authenticate(db, "root-old", PASSWORD)
    assert refused.value.code == "auth.account_expired"


def test_expired_is_what_signing_in_refuses(admin, app):
    from fastapi.testclient import TestClient

    _account("old", -timedelta(seconds=1))
    _account("soon", MINUTE)
    client = TestClient(app, client=tv.PEER)
    refused = client.post("/api/auth/login", json={"username": "old", "password": PASSWORD})
    assert (refused.status_code, refused.json()["code"]) == (401, "auth.account_expired")
    assert client.post("/api/auth/login",
                       json={"username": "soon", "password": PASSWORD}).status_code == 200
    items, _ = _inbox(admin)
    assert items["accounts_expired"]["count"] == 1
    assert items["accounts_expiring"]["sample"] == ["soon"]


def test_a_single_sign_on_account_renews_itself_and_is_neither(admin, quiet):
    """`test_sso_oidc` proves the renewal; nobody has to extend such an account."""
    sso = {"external_idp_id": "idp", "created_by": "sso:idp"}
    _account("sso-old", -MINUTE, external_subject="1", **sso)
    _account("sso-soon", timedelta(days=1), external_subject="2", **sso)
    _account("soon", timedelta(days=2))
    items, total = _inbox(admin)
    assert "accounts_expired" not in items
    assert items["accounts_expiring"]["sample"] == ["soon"]
    assert total == quiet + 1
    assert _listed(admin, "expiring") == ["soon"]
    assert _card(admin) == 1
    # a row says the same of itself, whoever renews it: the page words it by `source`
    rows = {u["username"]: u["expires_soon"] for u in admin.get("/api/users").json()["items"]}
    assert rows == {"sso-old": False, "sso-soon": True, "soon": True}
    # the accounts page still says what it is, and how the account signs in
    (row,) = admin.get("/api/users", params={"status": "expired"}).json()["items"]
    assert (row["username"], row["state"], row["source"]) == ("sso-old", "expired", "sso")


def test_each_registration_is_its_own_thing_and_links_to_the_pending_list(admin, quiet):
    for name in ("a", "b", "c"):
        _account(name, None, status="pending")
    items, total = _inbox(admin)
    assert items["accounts_pending"]["to"] == "/v2/users?status=pending"
    assert "as_one" not in items["accounts_pending"]
    assert total == quiet + 3


def test_the_expiring_filter_keeps_the_page_s_other_filters(admin):
    _account("ann", timedelta(days=2))
    _account("amy", timedelta(days=1), role="operator")
    _account("bo", timedelta(days=1))
    page = admin.get("/api/users", params={"status": "expiring", "q": "a", "limit": 1}).json()
    assert ([u["username"] for u in page["items"]], page["total"]) == (["amy"], 3)
    page = admin.get("/api/users", params={"status": "expiring", "role": "member"}).json()
    assert [u["username"] for u in page["items"]] == ["bo", "ann"]
    assert page["builtin"] is None  # it never expires


def test_only_who_reads_the_inbox_sees_the_accounts(admin, ada):
    _account("old", -MINUTE)
    _account("soon", timedelta(days=1))
    user_id, client = ada
    for role, answer in (("member", 403), ("operator", 403), ("admin", 200), ("steward", 200)):
        _set_role(user_id, role)
        assert client.get("/api/inbox").status_code == answer, role
        listed = client.get("/api/users", params={"status": "expiring"})
        assert listed.status_code == answer, role
