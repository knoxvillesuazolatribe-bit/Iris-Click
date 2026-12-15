"""Emergency SOS for the signed-in assistive user: contacts, activation, status.

Never fakes success: rows start "pending" and only the dispatcher marks
them sent or failed after a real delivery attempt.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.accounts import mobiles
from app.config import get_settings
from app.models.sos import SOS_FAILED, SOS_PENDING, SOS_SENT, SosContact, SosHistory
from app.models.timestamps import as_utc, utc_now
from app.models.user import ROLE_ADMIN, STATUS_ACTIVE, User
from app.services import system_settings_service
from app.services.sos_delivery import AccountsSms, EmailSender
from app.services.sos_dispatcher import CHANNEL_EMAIL, CHANNEL_SMS, dispatcher
from app.services.local_time import to_local
from app.services.system_log_service import log_activity

MAX_CONTACTS = 10
# A person with no city on file lives in Lapu-Lapu City (the PDAO's city).
DEFAULT_CITY = "Lapu-Lapu City"
# A second press within this window shows the alert already being sent.
DUPLICATE_WINDOW = timedelta(seconds=60)
# Pending this long with no sender working on it: the server restarted mid-retry.
STALE_PENDING = timedelta(minutes=5)
STOPPED_BY_RESTART = "Not sent: retrying stopped because the IrisClick server restarted."
NO_CONTACTS = "No emergency contacts yet. Ask a caregiver to add them first."
ADMIN_RELATIONSHIP = "IrisClick administrator"
# The administrators are alerted inside the IrisClick admin account (not by email): one row per SOS.
CHANNEL_ADMIN = "admin"
ADMIN_ALERT_NAME = "IrisClick administrators"
ADMIN_RECIPIENT = "IrisClick admin account"
ADMIN_WAITING = "Waiting for an administrator to see it."
# Admin pages show an alert nobody has handled for this long; older ones stay in the SOS report.
ADMIN_ALERT_WINDOW = timedelta(days=7)


class SosError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


# --- Administrators ----------------------------------------------------------

def admins_to_alert(db: Session, user: User) -> list[User]:
    """Every active administrator sees the SOS in the IrisClick admin account (not by email)."""
    admins = db.scalars(select(User).where(User.role == ROLE_ADMIN, User.status == STATUS_ACTIVE)
                        .order_by(User.full_name))
    return [a for a in admins if a.user_id != user.user_id]


# --- Contacts ----------------------------------------------------------------

def list_contacts(db: Session, user: User) -> list[SosContact]:
    return list(db.scalars(select(SosContact).where(SosContact.user_id == user.user_id)
                           .order_by(SosContact.contact_name, SosContact.contact_id)))


def _own_contact(db: Session, user: User, contact_id: int) -> SosContact:
    contact = db.get(SosContact, contact_id)
    if contact is None or contact.user_id != user.user_id:
        raise SosError(404, "That contact was not found.")
    return contact


def _log_contact(db: Session, kind: str, verb: str, user: User, actor: User | None) -> None:
    by = f" by {actor.full_name}" if actor is not None else ""
    log_activity(kind, f"Emergency contact {verb} for {user.full_name}{by}",
                 (actor or user).user_id, session=db)


def add_contact(db: Session, user: User, fields: dict, actor: User | None = None) -> SosContact:
    """``actor``: the admin making the change (Phase 8); None when it is the user."""
    if len(list_contacts(db, user)) >= MAX_CONTACTS:
        raise SosError(409, f"You can have up to {MAX_CONTACTS} emergency contacts.")
    contact = SosContact(user_id=user.user_id, **fields)
    db.add(contact)
    db.flush()
    _log_contact(db, "sos_contact_added", "added", user, actor)
    db.commit()
    db.refresh(contact)
    return contact


def update_contact(db: Session, user: User, contact_id: int, fields: dict,
                   actor: User | None = None) -> SosContact:
    contact = _own_contact(db, user, contact_id)
    for key, value in fields.items():
        setattr(contact, key, value)
    _log_contact(db, "sos_contact_updated", "changed", user, actor)
    db.commit()
    db.refresh(contact)
    return contact


def delete_contact(db: Session, user: User, contact_id: int, actor: User | None = None) -> None:
    db.delete(_own_contact(db, user, contact_id))
    _log_contact(db, "sos_contact_deleted", "deleted", user, actor)
    db.commit()


# --- Location and message ----------------------------------------------------

def location_text(user: User) -> str | None:
    """Address, barangay and city on file, or None when address and barangay are blank."""
    parts = []
    if user.address and user.address.strip():
        parts.append(user.address.strip())
    if user.barangay and user.barangay.strip():
        barangay = user.barangay.strip()
        parts.append(barangay if barangay.lower().startswith(("barangay", "brgy")) else f"Barangay {barangay}")
    if not parts:
        return None
    city = (user.city or "").strip() or DEFAULT_CITY
    return ", ".join([*parts, city])


SMS_SIGNATURE = "PDAO Lapu-Lapu"


def build_sms_message(user: User, location: str | None, when: datetime) -> str:
    """The SOS text for contacts reached by SMS: short (one or two texts) instead of the full email."""
    time_text = to_local(when).strftime("%b %d, %I:%M %p").replace(" 0", " ")  # Nov 19, 4:30 PM
    return (f"SOS: {user.full_name} needs help now. "
            f"Location: {location or 'unknown, please call them'}. Time: {time_text}. "
            f"Please call or go to them. - {SMS_SIGNATURE}")


def build_message(user: User, location: str | None, when: datetime, app_name: str = "IrisClick") -> str:
    time_text = to_local(when).strftime("%B %d, %Y at %I:%M %p")  # Philippine time, also on Vercel
    return "\n".join([
        f"EMERGENCY SOS: {user.full_name} needs help.",
        "",
        f"{user.full_name} pressed the SOS button in {app_name} and may need help right now.",
        f"Location: {location or 'No address on file. Please call them to find out where they are.'}",
        f"Time: {time_text}",
        "",
        "Please call them or go to them as soon as you can.",
        "",
        f"Sent by {app_name} (PDAO Lapu-Lapu City), a hands-free eye-gaze tool.",
    ])


# --- Activation --------------------------------------------------------------

def overview(db: Session, user: User) -> dict:
    contacts = list_contacts(db, user)
    return {"contacts": contacts, "location_text": location_text(user),
            "admins": [{"name": a.full_name} for a in admins_to_alert(db, user)],
            "email_configured": EmailSender(get_settings()).configured(),
            "sms_configured": AccountsSms().configured()}


def activate(db: Session, user: User, activation_id: str) -> str:
    """Creates one pending row per contact and starts sending; returns the activation id.

    The same id twice, or any press within DUPLICATE_WINDOW, returns the
    activation already in progress instead of alerting everyone again.
    """
    same = db.scalar(select(SosHistory.activation_id)
                     .where(SosHistory.activation_id == activation_id).limit(1))
    if same is not None:
        if not _belongs_to(db, user, activation_id):
            raise SosError(409, "Please press SOS again.")
        return activation_id
    # A recent SOS that is sending or sent wins; one that fully failed may be retried. The admin
    # account's alert is always there at once, so with contacts it does not block that retry.
    since = utc_now() - DUPLICATE_WINDOW
    contacts = list_contacts(db, user)
    query = (select(SosHistory.activation_id)
             .where(SosHistory.user_id == user.user_id, SosHistory.date_sent >= since,
                    SosHistory.status.in_((SOS_PENDING, SOS_SENT))))
    if contacts:
        query = query.where(or_(SosHistory.channel.is_(None), SosHistory.channel != CHANNEL_ADMIN))
    recent = db.scalar(query.order_by(SosHistory.date_sent.desc()).limit(1))
    if recent is not None:
        return recent

    admins = admins_to_alert(db, user)
    if not contacts and not admins:
        raise SosError(409, NO_CONTACTS)
    now = utc_now()
    location = location_text(user)
    message = build_message(user, location, now,
                            system_settings_service.app_name(db, get_settings()))
    sms_message = build_sms_message(user, location, now)  # SMS contacts get the short text
    rows = []
    for contact in contacts:
        for channel in alert_channels(contact):  # owner: a contact with both gets a text AND an email
            rows.append(SosHistory(
                user_id=user.user_id, contact_id=contact.contact_id, activation_id=activation_id,
                channel=channel,
                recipient=contact.email_address if channel == CHANNEL_EMAIL else contact.contact_number,
                message_sent=message if channel == CHANNEL_EMAIL else sms_message,
                location_text=location, status=SOS_PENDING, date_sent=now))
    if admins:  # one alert in the admin account, shown to every administrator: there at once
        rows.append(SosHistory(
            user_id=user.user_id, contact_id=None, activation_id=activation_id, channel=CHANNEL_ADMIN,
            recipient=ADMIN_RECIPIENT, message_sent=message, location_text=location, status=SOS_SENT,
            date_sent=now))
    db.add_all(rows)
    db.flush()
    row_ids = [r.sos_id for r in rows if r.channel != CHANNEL_ADMIN]  # only texts and emails are sent
    log_activity("sos_activated",
                 f"{user.full_name} activated SOS: alerting {len(contacts)} contact(s) and the admin account, "
                 f"{len(rows)} alert(s)" if admins else
                 f"{user.full_name} activated SOS: alerting {len(contacts)} contact(s), {len(rows)} alert(s)",
                 user.user_id, session=db)
    db.commit()
    dispatcher.submit(activation_id, row_ids, user.user_id, user.full_name)
    return activation_id


def alert_channels(contact: SosContact) -> list[str]:
    """How one contact is alerted: a text to a mobile number and an email, each when there is one.
    A number that is not a mobile (e.g. a landline) is skipped when there is an email to use instead;
    with no email it is still tried, so the SOS screen says why it could not be texted."""
    channels = []
    if contact.contact_number and (mobiles.normalize_mobile(contact.contact_number) or not contact.email_address):
        channels.append(CHANNEL_SMS)
    if contact.email_address:
        channels.append(CHANNEL_EMAIL)
    return channels


def _belongs_to(db: Session, user: User, activation_id: str) -> bool:
    owner = db.scalar(select(SosHistory.user_id)
                      .where(SosHistory.activation_id == activation_id).limit(1))
    return owner == user.user_id


@dataclass(frozen=True)
class AlertStatus:
    contact_name: str
    relationship: str | None
    channel: str
    recipient: str | None
    status: str
    detail: str | None


def activation_view(db: Session, user: User, activation_id: str) -> dict:
    # The sender updates these rows from its own session; always read them fresh.
    rows = list(db.scalars(select(SosHistory)
                           .where(SosHistory.activation_id == activation_id,
                                  SosHistory.user_id == user.user_id)
                           .order_by(SosHistory.sos_id)
                           .execution_options(populate_existing=True)))
    if not rows:
        raise SosError(404, "That SOS was not found.")
    now = utc_now()
    changed = False
    for row in rows:
        if (row.status == SOS_PENDING and not dispatcher.is_active(row.sos_id)
                and now - as_utc(row.date_sent) > STALE_PENDING):
            row.status, row.error_detail = SOS_FAILED, STOPPED_BY_RESTART
            changed = True
    if changed:
        db.commit()

    contacts = {c.contact_id: c for c in list_contacts(db, user)}
    # Older SOS rows emailed each administrator: still named by their address.
    admin_names = {(a.email or "").lower(): a.full_name for a in db.scalars(
        select(User).where(User.role == ROLE_ADMIN, User.email.is_not(None)))}
    alerts = []
    for row in rows:
        if row.channel == CHANNEL_ADMIN:
            alerts.append(AlertStatus(
                contact_name=ADMIN_ALERT_NAME, relationship=None, channel=CHANNEL_ADMIN,
                recipient=ADMIN_RECIPIENT, status=row.status, detail=_handled_text(db, row)))
            continue
        contact = contacts.get(row.contact_id)
        admin = admin_names.get((row.recipient or "").lower()) if row.contact_id is None else None
        alerts.append(AlertStatus(
            contact_name=contact.contact_name if contact else admin or row.recipient or "Removed contact",
            relationship=contact.relationship if contact else ADMIN_RELATIONSHIP if admin else None,
            channel=row.channel or CHANNEL_EMAIL, recipient=row.recipient, status=row.status,
            detail=row.error_detail))
    return {
        "activation_id": activation_id,
        "activated_at": min(as_utc(r.date_sent) for r in rows),
        "location_text": rows[0].location_text,
        "total": len(rows),
        # A contact counts as notified when at least one of their alerts (text or email) was sent.
        # Admins (and removed contacts) have no contact id: each counts once by address.
        "contacts_total": len({r.contact_id or r.recipient for r in rows}),
        "contacts_notified": len({r.contact_id or r.recipient for r in rows if r.status == SOS_SENT}),
        "sent": sum(r.status == SOS_SENT for r in rows),
        "failed": sum(r.status == SOS_FAILED for r in rows),
        "pending": sum(r.status == SOS_PENDING for r in rows),
        "alerts": alerts,
    }


def cancel(db: Session, user: User) -> None:
    """The countdown was cancelled: nothing was sent (recorded in system_logs only)."""
    log_activity("sos_cancelled", f"{user.full_name} cancelled SOS before it was sent",
                 user.user_id, session=db)
    db.commit()


# --- The administrators' alert -------------------------------------------------

def _handled_text(db: Session, row: SosHistory) -> str:
    if row.handled_at is None:
        return ADMIN_WAITING
    admin = db.get(User, row.handled_by) if row.handled_by else None
    when = to_local(as_utc(row.handled_at)).strftime("%I:%M %p").lstrip("0")
    return f"Seen by {admin.full_name if admin else 'an administrator'} at {when}. They are handling it."


def open_admin_alerts(db: Session) -> list[dict]:
    """SOS alerts no administrator has handled yet (newest first), for every admin page."""
    since = utc_now() - ADMIN_ALERT_WINDOW
    rows = db.scalars(select(SosHistory)
                      .where(SosHistory.channel == CHANNEL_ADMIN, SosHistory.handled_at.is_(None),
                             SosHistory.date_sent >= since)
                      .order_by(SosHistory.date_sent.desc())
                      .execution_options(populate_existing=True))
    alerts = []
    for row in rows:
        person = db.get(User, row.user_id)
        alerts.append({
            "activation_id": row.activation_id,
            "user_id": row.user_id,
            "user_name": person.full_name if person else "A removed user",
            "location_text": row.location_text,
            "activated_at": as_utc(row.date_sent),
        })
    return alerts


def handle_admin_alert(db: Session, activation_id: str, admin: User) -> dict:
    """An administrator pressed "I'm handling it": the alert clears for every admin and the
    person's SOS screen says who saw it. Pressing it again changes nothing."""
    row = db.scalar(select(SosHistory).where(SosHistory.activation_id == activation_id,
                                             SosHistory.channel == CHANNEL_ADMIN).limit(1))
    if row is None:
        raise SosError(404, "That SOS alert was not found.")
    if row.handled_at is None:
        row.handled_at, row.handled_by = utc_now(), admin.user_id
        person = db.get(User, row.user_id)
        log_activity("sos_handled",
                     f"{admin.full_name} is handling the SOS of {person.full_name if person else 'a removed user'}",
                     admin.user_id, session=db)
        db.commit()
    return {"activation_id": activation_id, "detail": _handled_text(db, row)}
