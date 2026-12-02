"""SOS alerts the IrisClick administrators too (by email; admins have no phone number on file)."""

from app.services.sos_dispatcher import CHANNEL_EMAIL
from tests.auth.conftest import api, fresh_throttle, make_user, profiles_dir  # noqa: F401
from tests.home.test_sos_routes import _activate, _add, _rows, ana, email  # noqa: F401


def _admin(make_user, name="PDAO Admin", address="pdao@example.com", status="active"):  # noqa: F811
    return make_user(name, role="admin", status=status, email=address, password="Admin-pass-123")


def test_every_active_admin_gets_the_sos_email(api, ana, email, make_user, test_database):  # noqa: F811
    _admin(make_user)
    _admin(make_user, "Second Admin", "second@example.com")
    _admin(make_user, "Old Admin", "old@example.com", status="inactive")  # inactive: not alerted
    _add(api)
    view = _activate(api).json()

    assert sorted(to for to, *_ in email.sent) == ["maria@example.com", "pdao@example.com", "second@example.com"]
    assert (view["total"], view["sent"], view["contacts_total"], view["contacts_notified"]) == (3, 3, 3, 3)
    admins = [a for a in view["alerts"] if a["relationship"] == "IrisClick administrator"]
    assert sorted(a["contact_name"] for a in admins) == ["PDAO Admin", "Second Admin"]
    assert all(a["channel"] == CHANNEL_EMAIL for a in admins)
    admin_rows = [r for r in _rows(test_database) if r.contact_id is None]
    assert len(admin_rows) == 2 and "Ana Cruz needs help" in admin_rows[0].message_sent


def test_an_admin_who_is_already_a_contact_gets_one_email(api, ana, email, make_user):  # noqa: F811
    _admin(make_user)
    _add(api, name="PDAO office", email_address="PDAO@example.com")
    view = _activate(api).json()
    assert [to.lower() for to, *_ in email.sent] == ["pdao@example.com"] and view["total"] == 1


def test_with_no_contacts_sos_still_reaches_the_admin(api, ana, email, make_user):  # noqa: F811
    assert _activate(api).status_code == 409  # nobody at all: refused, as before
    _admin(make_user)
    response = _activate(api)
    assert response.status_code == 200, response.text
    assert [to for to, *_ in email.sent] == ["pdao@example.com"]


def test_the_sos_screen_lists_the_admins(api, ana, email, make_user):  # noqa: F811
    _admin(make_user)
    overview = api.get("/api/me/sos").json()
    assert overview["admins"] == [{"name": "PDAO Admin", "email": "pdao@example.com"}]
