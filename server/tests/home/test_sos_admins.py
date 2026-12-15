"""SOS alerts the IrisClick administrators inside the admin account (not by email): one alert per
SOS that every admin page shows until an administrator presses "I'm handling it"."""

from app.services import sos_service
from app.services.sos_delivery import DeliveryError
from tests.auth.conftest import ADMIN_EMAIL, ADMIN_PASSWORD, api, fresh_throttle, make_user, profiles_dir  # noqa: F401
from tests.home.test_sos_routes import _activate, _add, _rows, _sign_in, ana, email  # noqa: F401


def _admin(make_user, name="PDAO Admin", address=ADMIN_EMAIL, status="active"):  # noqa: F811
    return make_user(name, role="admin", status=status, email=address, password=ADMIN_PASSWORD)


def _as_admin(api, address=ADMIN_EMAIL):  # noqa: F811
    response = api.post("/api/auth/admin/login", json={"email": address, "password": ADMIN_PASSWORD})
    assert response.status_code == 200, response.text


def _admin_rows(factory):
    return [r for r in _rows(factory) if r.channel == sos_service.CHANNEL_ADMIN]


def test_admins_get_one_alert_in_the_admin_account_and_no_email(api, ana, email, make_user, test_database):  # noqa: F811
    _admin(make_user)
    _admin(make_user, "Second Admin", "second@example.com")
    _admin(make_user, "Old Admin", "old@example.com", status="inactive")
    _add(api)
    view = _activate(api).json()

    assert [to for to, *_ in email.sent] == ["maria@example.com"]  # only the contact is emailed
    rows = _admin_rows(test_database)
    assert len(rows) == 1 and rows[0].status == "sent" and rows[0].contact_id is None
    assert "Ana Cruz needs help" in rows[0].message_sent and rows[0].location_text.startswith("12 Mabini St.")
    admin = [a for a in view["alerts"] if a["channel"] == "admin"]
    assert admin == [{"contact_name": "IrisClick administrators", "relationship": None, "channel": "admin",
                      "recipient": "IrisClick admin account", "status": "sent",
                      "detail": sos_service.ADMIN_WAITING}]
    assert (view["total"], view["sent"], view["contacts_total"], view["contacts_notified"]) == (2, 2, 2, 2)


def test_every_admin_sees_the_alert_until_one_handles_it(api, ana, email, make_user, test_database):  # noqa: F811
    _admin(make_user)
    _admin(make_user, "Second Admin", "second@example.com")
    _add(api)
    activation = _activate(api).json()["activation_id"]

    _as_admin(api, "second@example.com")
    alerts = api.get("/api/admin/sos/alerts").json()
    assert [(a["activation_id"], a["user_name"]) for a in alerts] == [(activation, "Ana Cruz")]
    assert alerts[0]["location_text"].startswith("12 Mabini St.")

    _as_admin(api)
    handled = api.post(f"/api/admin/sos/alerts/{activation}/handled")
    assert handled.status_code == 200 and handled.json()["detail"].startswith("Seen by PDAO Admin at ")
    assert api.get("/api/admin/sos/alerts").json() == []  # gone for this admin...
    _as_admin(api, "second@example.com")
    assert api.get("/api/admin/sos/alerts").json() == []  # ...and for every other admin
    again = api.post(f"/api/admin/sos/alerts/{activation}/handled")  # a second press changes nothing
    assert again.json()["detail"].startswith("Seen by PDAO Admin at ")
    assert _admin_rows(test_database)[0].handled_by is not None

    _sign_in(api, ana)  # the person's SOS screen says an administrator saw it
    view = api.get(f"/api/me/sos/activations/{activation}").json()
    admin = [a for a in view["alerts"] if a["channel"] == "admin"][0]
    assert admin["detail"].startswith("Seen by PDAO Admin at ") and admin["detail"].endswith("handling it.")


def test_with_no_contacts_sos_still_reaches_the_admin_account(api, ana, email, make_user):  # noqa: F811
    assert _activate(api).status_code == 409  # nobody at all: refused, as before
    _admin(make_user)
    response = _activate(api)
    assert response.status_code == 200, response.text
    assert email.sent == []
    assert [a["channel"] for a in response.json()["alerts"]] == ["admin"]
    assert _activate(api).json()["activation_id"] == response.json()["activation_id"]  # no second alert


def test_failed_contact_alerts_can_still_be_retried(api, ana, email, make_user, test_database):  # noqa: F811
    _admin(make_user)
    _add(api)
    email.script["maria@example.com"] = [DeliveryError("Password refused.", retryable=False)]
    first = _activate(api).json()
    assert first["failed"] == 1  # the contact failed; the admin account still has the alert
    second = _activate(api).json()
    assert second["activation_id"] != first["activation_id"] and second["sent"] == 2


def test_the_sos_screen_lists_the_admins_without_an_email(api, ana, email, make_user):  # noqa: F811
    _admin(make_user)
    overview = api.get("/api/me/sos").json()
    assert overview["admins"] == [{"name": "PDAO Admin", "email": None}]


def test_only_admins_see_or_handle_sos_alerts(api, ana, email, make_user):  # noqa: F811
    _admin(make_user)
    _add(api)
    activation = _activate(api).json()["activation_id"]
    assert api.get("/api/admin/sos/alerts").status_code == 403
    assert api.post(f"/api/admin/sos/alerts/{activation}/handled").status_code == 403
    _as_admin(api)
    assert api.post("/api/admin/sos/alerts/not-a-real-sos/handled").status_code == 404
