"""Back office: who can sign in to it.

Every administrator can do everything, including managing other administrators
- there are no levels. So the guard rails here are about mistakes and an
unattended screen rather than about rank:

- Anything that sets a password asks for the password of whoever is signed in.
  A back office left open on a shared PC cannot then be used to add a login,
  or take over someone else's, without anybody noticing.
- Nobody can disable their own account. Whoever is signed in is active, so
  this also means there is always at least one administrator left.
- There is no delete. Manual entries, voids and enrolments name the admin who
  made them; disabling keeps that trail where deleting would blank it.
- Disabling an account, or resetting its password, signs it out everywhere at
  once (see the user loader in app/__init__.py and AdminUser.get_id).
"""

from __future__ import annotations

from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required, login_user
from flask_login.config import COOKIE_NAME
from flask_wtf import FlaskForm
from sqlalchemy import func, select
from wtforms import PasswordField, StringField
from wtforms.validators import DataRequired, EqualTo, Length, Regexp

from ..extensions import db
from ..models import AdminUser
from ..security import record_attempt, within_rate

bp = Blueprint("administrators", __name__, url_prefix="/admin/administrators")


@bp.before_request
@login_required
def require_login():
    """Every route here needs a signed-in administrator."""
    return None


# --------------------------------------------------------------------------
# Forms
# --------------------------------------------------------------------------
def _strip(value):
    return value.strip() if isinstance(value, str) else value


_PASSWORD_LENGTH = Length(min=10, max=72, message="Use between 10 and 72 characters.")
_PASSWORDS_MATCH = EqualTo("password", message="The two passwords do not match.")


class NewAdministratorForm(FlaskForm):
    full_name = StringField(
        "Name", validators=[DataRequired(), Length(max=128)], filters=[_strip]
    )
    username = StringField(
        "Username",
        validators=[
            DataRequired(),
            Length(min=3, max=64),
            Regexp(
                r"^[A-Za-z0-9._-]+$",
                message="Letters, numbers, dots, dashes and underscores only - no spaces.",
            ),
        ],
        filters=[_strip],
    )
    password = PasswordField("Password", validators=[DataRequired(), _PASSWORD_LENGTH])
    confirm = PasswordField("Confirm password", validators=[DataRequired(), _PASSWORDS_MATCH])
    your_password = PasswordField("Your password", validators=[DataRequired()])


class NameForm(FlaskForm):
    full_name = StringField(
        "Name", validators=[DataRequired(), Length(max=128)], filters=[_strip]
    )


class PasswordForm(FlaskForm):
    password = PasswordField("New password", validators=[DataRequired(), _PASSWORD_LENGTH])
    confirm = PasswordField(
        "Confirm new password", validators=[DataRequired(), _PASSWORDS_MATCH]
    )
    your_password = PasswordField("Your password", validators=[DataRequired()])


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _field_error(field, message: str) -> None:
    """Report a check made after validation on the field it belongs to."""
    field.errors = list(field.errors) + [message]


def _confirm_own_password(field) -> bool:
    """Check *field* against the signed-in administrator's password.

    Wrong guesses count against the same limit as the login form, so a session
    left open cannot be used to work through password guesses here instead.
    """
    limit = current_app.config.get("LOGIN_RATE_LIMIT", 0)
    window = current_app.config.get("LOGIN_RATE_WINDOW", 300)
    if not within_rate("login", limit, window):
        _field_error(field, "Too many wrong passwords. Wait a few minutes and try again.")
        return False
    if current_user.check_password(field.data or ""):
        return True
    record_attempt("login", window)
    _field_error(field, "That is not your password.")
    return False


def _apply_password(admin: AdminUser, field) -> bool:
    """Set *admin*'s password from *field*; False, with the reason, if refused."""
    try:
        admin.set_password(field.data or "")
    except ValueError as exc:
        # The byte limit: 72 characters can be more than 72 bytes once there
        # are accented letters or symbols in it.
        _field_error(field, str(exc))
        return False
    return True


def _is_self(admin: AdminUser) -> bool:
    return admin.id == current_user.id


def _log(action: str, admin: AdminUser) -> None:
    current_app.logger.info(
        "Administrator %r %s administrator %r.", current_user.username, action, admin.username
    )


def _render_index(form: NewAdministratorForm | None = None, open_dialog: bool = False):
    admins = db.session.scalars(
        select(AdminUser).order_by(
            AdminUser.is_active_flag.desc(), func.lower(AdminUser.username)
        )
    ).all()
    return render_template(
        "admin/administrators.html",
        admins=admins,
        form=form or NewAdministratorForm(formdata=None),
        open_dialog=open_dialog,
    )


def _render_detail(
    admin: AdminUser,
    name_form: NameForm | None = None,
    password_form: PasswordForm | None = None,
):
    # formdata=None on the forms that were not submitted, so they show what is
    # stored rather than anything from this POST - a bare FlaskForm() reads the
    # current request whichever form it was meant for.
    return render_template(
        "admin/administrator_detail.html",
        admin=admin,
        is_self=_is_self(admin),
        name_form=name_form or NameForm(formdata=None, obj=admin),
        password_form=password_form or PasswordForm(formdata=None),
    )


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
@bp.get("")
def index():
    return _render_index()


@bp.post("")
def create():
    form = NewAdministratorForm()
    if not form.validate_on_submit():
        return _render_index(form, open_dialog=True)

    username = form.username.data
    # Case-insensitive, as MySQL compares usernames: "JSmith" and "jsmith"
    # cannot both exist there, so say so here rather than fail on the insert.
    clash = db.session.scalars(
        select(AdminUser).where(func.lower(AdminUser.username) == username.lower())
    ).first()
    if clash is not None:
        _field_error(form.username, f"The username {clash.username!r} is already taken.")
        return _render_index(form, open_dialog=True)

    if not _confirm_own_password(form.your_password):
        return _render_index(form, open_dialog=True)

    admin = AdminUser(username=username, full_name=form.full_name.data)
    if not _apply_password(admin, form.password):
        return _render_index(form, open_dialog=True)

    db.session.add(admin)
    db.session.commit()
    _log("added", admin)
    flash(
        f"Added {admin.display_name}. They sign in as {admin.username!r} with the "
        "password you set - give it to them in person rather than by email.",
        "success",
    )
    return redirect(url_for(".index"))


@bp.get("/<int:admin_id>")
def detail(admin_id: int):
    return _render_detail(db.get_or_404(AdminUser, admin_id))


@bp.post("/<int:admin_id>/name")
def rename(admin_id: int):
    admin = db.get_or_404(AdminUser, admin_id)
    form = NameForm()
    if not form.validate_on_submit():
        return _render_detail(admin, name_form=form)

    admin.full_name = form.full_name.data
    db.session.commit()
    flash(f"Saved the name {admin.display_name}.", "success")
    return redirect(url_for(".detail", admin_id=admin.id))


@bp.post("/<int:admin_id>/password")
def set_password(admin_id: int):
    admin = db.get_or_404(AdminUser, admin_id)
    form = PasswordForm()
    if not form.validate_on_submit():
        return _render_detail(admin, password_form=form)
    if not _confirm_own_password(form.your_password):
        return _render_detail(admin, password_form=form)
    if not _apply_password(admin, form.password):
        return _render_detail(admin, password_form=form)

    db.session.commit()

    if _is_self(admin):
        # The new password has just invalidated this browser's session along
        # with every other one. Sign this browser straight back in, keeping
        # "keep me signed in" if it was on, so only the others are thrown out.
        cookie = current_app.config.get("REMEMBER_COOKIE_NAME", COOKIE_NAME)
        login_user(admin, remember=cookie in request.cookies)
        _log("changed the password of", admin)
        flash(
            "Password changed. Anywhere else you were signed in has been signed out.",
            "success",
        )
    else:
        _log("reset the password of", admin)
        flash(
            f"Password reset for {admin.display_name}. Anywhere they were signed in "
            "has been signed out. Give them the new password in person.",
            "success",
        )
    return redirect(url_for(".detail", admin_id=admin.id))


@bp.post("/<int:admin_id>/disable")
def disable(admin_id: int):
    admin = db.get_or_404(AdminUser, admin_id)
    if _is_self(admin):
        flash(
            "You cannot disable your own account. Ask another administrator to do it.",
            "error",
        )
        return redirect(url_for(".detail", admin_id=admin.id))

    if admin.is_active:
        admin.is_active_flag = False
        db.session.commit()
        _log("disabled", admin)
    flash(
        f"Disabled {admin.display_name}. They have been signed out and cannot sign in "
        "until re-enabled.",
        "success",
    )
    return redirect(url_for(".detail", admin_id=admin.id))


@bp.post("/<int:admin_id>/enable")
def enable(admin_id: int):
    admin = db.get_or_404(AdminUser, admin_id)
    if not admin.is_active:
        admin.is_active_flag = True
        db.session.commit()
        _log("re-enabled", admin)
    flash(
        f"Re-enabled {admin.display_name}. They sign in with the password they had; "
        "reset it below if they no longer know it.",
        "success",
    )
    return redirect(url_for(".detail", admin_id=admin.id))
