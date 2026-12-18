"""The Administrators page: adding, resetting, disabling - and that it takes effect.

Most of these run two browsers at once - one administrator acting on another -
so they use their own app fixture rather than the shared ``client``. That one
holds an app context open for the whole test, Flask-Login caches the signed-in
user on it, and a sign-out would never be noticed: every "they have been
signed out" test here would pass whether or not anything happened. See the
note on ``served_app`` in test_session.py.
"""

from __future__ import annotations

import re

import pytest
from sqlalchemy import select

from app import create_app
from app.extensions import db as _db
from app.models import AdminUser
from app.security import reset_rate_limits

PASSWORD = "correct-horse-battery"  # "office", the administrator doing things
THEIR_PASSWORD = "staple-lamp-orchard"  # "jsmith", the one being managed
NEW_PASSWORD = "river-copper-window"


@pytest.fixture
def served_app():
    application = create_app("testing")
    with application.app_context():
        _db.create_all()
        user = AdminUser(username="office", full_name="Office")
        user.set_password(PASSWORD)
        _db.session.add(user)
        _db.session.commit()

    yield application

    with application.app_context():
        _db.session.remove()
        _db.drop_all()
    reset_rate_limits()


def add_admin(app, username="jsmith", password=THEIR_PASSWORD, full_name="Jo Smith",
              active=True) -> int:
    with app.app_context():
        user = AdminUser(username=username, full_name=full_name)
        user.set_password(password)
        user.is_active_flag = active
        _db.session.add(user)
        _db.session.commit()
        return user.id


def find(app, username):
    """(id, full_name, is_active) for *username*, or None."""
    with app.app_context():
        user = _db.session.scalars(
            select(AdminUser).where(AdminUser.username == username)
        ).first()
        return None if user is None else (user.id, user.full_name, user.is_active)


def admin_count(app) -> int:
    with app.app_context():
        return len(_db.session.scalars(select(AdminUser)).all())


def office_id(app) -> int:
    return find(app, "office")[0]


def sign_in(client, username="office", password=PASSWORD, remember=False):
    data = {"username": username, "password": password}
    if remember:
        data["remember"] = "y"
    return client.post("/login", data=data)


def signed_in(client) -> bool:
    response = client.get("/admin/")
    if response.status_code == 200:
        return True
    assert response.status_code == 302 and "/login" in response.headers["Location"]
    return False


@pytest.fixture
def office(served_app):
    client = served_app.test_client()
    assert sign_in(client).status_code == 302
    return client


def new_admin_form(**overrides):
    data = {
        "full_name": "Jo Smith",
        "username": "jsmith",
        "password": THEIR_PASSWORD,
        "confirm": THEIR_PASSWORD,
        "your_password": PASSWORD,
    }
    data.update(overrides)
    return data


def password_form(new=NEW_PASSWORD, confirm=None, yours=PASSWORD):
    return {"password": new, "confirm": new if confirm is None else confirm,
            "your_password": yours}


# --- the pages ------------------------------------------------------------------
def test_the_page_needs_a_signed_in_administrator(served_app):
    client = served_app.test_client()
    for url in ("/admin/administrators", "/admin/administrators/1"):
        response = client.get(url)
        assert response.status_code == 302
        assert "/login" in response.headers["Location"]


def test_the_page_lists_every_account_and_marks_you(served_app, office):
    add_admin(served_app, "jsmith", full_name="Jo Smith")
    add_admin(served_app, "leaver", full_name="Old Leaver", active=False)

    body = office.get("/admin/administrators").data.decode()

    assert "Jo Smith" in body and "Old Leaver" in body and "Office" in body
    assert "Disabled" in body
    assert ">You</span>" in body
    assert "3 accounts" in body


def test_every_office_page_links_to_it(served_app, office):
    body = office.get("/admin/").data.decode()
    assert 'href="/admin/administrators"' in body


def test_an_unknown_administrator_is_a_404(served_app, office):
    assert office.get("/admin/administrators/999").status_code == 404


# --- adding ---------------------------------------------------------------------
def test_an_added_administrator_can_sign_in(served_app, office):
    response = office.post("/admin/administrators", data=new_admin_form())

    assert response.status_code == 302
    assert find(served_app, "jsmith")[1:] == ("Jo Smith", True)

    theirs = served_app.test_client()
    assert sign_in(theirs, "jsmith", THEIR_PASSWORD).status_code == 302
    assert signed_in(theirs)


def test_adding_needs_your_own_password(served_app, office):
    response = office.post(
        "/admin/administrators", data=new_admin_form(your_password="not-my-password")
    )

    assert response.status_code == 200
    assert "That is not your password." in response.data.decode()
    assert find(served_app, "jsmith") is None


def test_a_rejected_form_comes_back_open_with_the_reason(served_app, office):
    body = office.post(
        "/admin/administrators", data=new_admin_form(confirm="something-else")
    ).data.decode()

    assert 'data-open="true"' in body
    assert "The two passwords do not match." in body
    assert 'value="Jo Smith"' in body  # what was typed is still there
    assert find(served_app, "jsmith") is None


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"username": "jo smith"}, "no spaces"),
        ({"username": "jo"}, "between 3 and 64"),
        ({"full_name": "  "}, "This field is required."),
        ({"password": "short", "confirm": "short"}, "Use between 10 and 72 characters."),
        # 40 characters, so the length check passes, but 80 bytes - more than
        # bcrypt reads. Refused rather than quietly cut short.
        ({"password": "é" * 40, "confirm": "é" * 40}, "72 bytes or fewer"),
    ],
)
def test_bad_details_are_refused(served_app, office, overrides, message):
    body = office.post(
        "/admin/administrators", data=new_admin_form(**overrides)
    ).data.decode()

    assert message in body
    assert admin_count(served_app) == 1


def test_a_username_that_differs_only_in_case_is_taken(served_app, office):
    """MySQL compares usernames case-insensitively, so this would fail there."""
    body = office.post(
        "/admin/administrators", data=new_admin_form(username="OFFICE")
    ).data.decode()

    assert "already taken" in body
    assert admin_count(served_app) == 1


def test_wrong_passwords_here_count_towards_the_login_limit(served_app, office):
    """Otherwise an open session is a way round the login rate limit."""
    served_app.config["LOGIN_RATE_LIMIT"] = 2
    for _ in range(2):
        office.post("/admin/administrators", data=new_admin_form(your_password="guess-guess"))

    body = office.post("/admin/administrators", data=new_admin_form()).data.decode()

    assert "Too many wrong passwords" in body
    assert find(served_app, "jsmith") is None
    stranger = served_app.test_client()
    assert sign_in(stranger).status_code == 429


# --- resetting a password -------------------------------------------------------
def test_resetting_a_password_signs_them_out_everywhere(served_app, office):
    their_id = add_admin(served_app)
    theirs = served_app.test_client()
    sign_in(theirs, "jsmith", THEIR_PASSWORD)
    assert signed_in(theirs)

    response = office.post(
        f"/admin/administrators/{their_id}/password", data=password_form()
    )

    assert response.status_code == 302
    assert not signed_in(theirs)
    assert sign_in(theirs, "jsmith", THEIR_PASSWORD).status_code == 401
    assert sign_in(theirs, "jsmith", NEW_PASSWORD).status_code == 302
    assert signed_in(theirs)


def test_keep_me_signed_in_does_not_survive_a_reset(served_app, office):
    """The cookie that outlives the session is exactly what a reset must end."""
    their_id = add_admin(served_app)
    theirs = served_app.test_client()
    sign_in(theirs, "jsmith", THEIR_PASSWORD, remember=True)

    # The control: with the session gone, the remember cookie signs them back in.
    theirs.delete_cookie("session")
    assert signed_in(theirs)

    office.post(f"/admin/administrators/{their_id}/password", data=password_form())

    theirs.delete_cookie("session")
    assert not signed_in(theirs)


def test_resetting_needs_your_own_password(served_app, office):
    their_id = add_admin(served_app)

    body = office.post(
        f"/admin/administrators/{their_id}/password",
        data=password_form(yours=THEIR_PASSWORD),  # theirs, not yours
    ).data.decode()

    assert "That is not your password." in body
    assert sign_in(served_app.test_client(), "jsmith", THEIR_PASSWORD).status_code == 302


def test_changing_your_own_password_keeps_this_browser_signed_in(served_app, office):
    elsewhere = served_app.test_client()
    sign_in(elsewhere)

    response = office.post(
        f"/admin/administrators/{office_id(served_app)}/password", data=password_form()
    )

    assert response.status_code == 302
    assert signed_in(office)
    assert not signed_in(elsewhere)
    assert sign_in(served_app.test_client(), "office", NEW_PASSWORD).status_code == 302


def test_your_own_page_asks_for_your_current_password(served_app, office):
    body = office.get(f"/admin/administrators/{office_id(served_app)}").data.decode()

    assert "Change your password" in body
    assert "Current password" in body


def test_a_password_error_leaves_the_name_box_alone(served_app, office):
    """The page re-rendered for a password error still shows the stored name."""
    their_id = add_admin(served_app)

    body = office.post(
        f"/admin/administrators/{their_id}/password",
        data=password_form(confirm="something-else"),
    ).data.decode()

    assert "The two passwords do not match." in body
    assert 'value="Jo Smith"' in body


# --- name -----------------------------------------------------------------------
def test_renaming(served_app, office):
    their_id = add_admin(served_app)

    response = office.post(
        f"/admin/administrators/{their_id}/name", data={"full_name": "  Joanna Smith "}
    )

    assert response.status_code == 302
    assert find(served_app, "jsmith")[1] == "Joanna Smith"


# --- disabling ------------------------------------------------------------------
def test_disabling_signs_them_out_at_once(served_app, office):
    their_id = add_admin(served_app)
    theirs = served_app.test_client()
    sign_in(theirs, "jsmith", THEIR_PASSWORD, remember=True)
    assert signed_in(theirs)

    response = office.post(f"/admin/administrators/{their_id}/disable")

    assert response.status_code == 302
    assert find(served_app, "jsmith")[2] is False
    assert not signed_in(theirs)
    theirs.delete_cookie("session")  # nor does keep-me-signed-in bring them back
    assert not signed_in(theirs)
    assert sign_in(theirs, "jsmith", THEIR_PASSWORD).status_code == 403


def test_you_cannot_disable_yourself(served_app, office):
    response = office.post(
        f"/admin/administrators/{office_id(served_app)}/disable", follow_redirects=True
    )

    assert "You cannot disable your own account" in response.data.decode()
    assert find(served_app, "office")[2] is True
    assert signed_in(office)


def test_your_own_page_offers_no_disable_button(served_app, office):
    body = office.get(f"/admin/administrators/{office_id(served_app)}").data.decode()
    assert "Disable account" not in body


def test_re_enabling_restores_access_with_the_old_password(served_app, office):
    their_id = add_admin(served_app, active=False)
    assert sign_in(served_app.test_client(), "jsmith", THEIR_PASSWORD).status_code == 403

    office.post(f"/admin/administrators/{their_id}/enable")

    assert find(served_app, "jsmith")[2] is True
    assert sign_in(served_app.test_client(), "jsmith", THEIR_PASSWORD).status_code == 302


def test_the_disable_prompt_survives_an_apostrophe(served_app, office):
    """Inside inline JavaScript, O'Brien would end the string early - the
    script fails, and the form submits without asking."""
    their_id = add_admin(served_app, "obrien", full_name="Pat O'Brien")

    body = office.get(f"/admin/administrators/{their_id}").data.decode()

    assert 'onsubmit="return confirm(this.dataset.confirm);"' in body
    assert "data-confirm=\"Disable Pat O&#39;Brien?" in body


# --- sessions -------------------------------------------------------------------
def test_a_session_from_before_tokens_is_signed_out(served_app):
    """Cookies issued before this change hold the bare id. They are refused, so
    upgrading signs everyone out once - deliberately."""
    client = served_app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(office_id(served_app))
        session["_fresh"] = True

    assert not signed_in(client)


def test_the_session_does_not_carry_the_password_hash(served_app):
    client = served_app.test_client()
    sign_in(client)
    with client.session_transaction() as session:
        user_id = session["_user_id"]
    with served_app.app_context():
        password_hash = _db.session.get(AdminUser, office_id(served_app)).password_hash

    raw_id, token = user_id.split(":")
    assert raw_id == str(office_id(served_app))
    assert token not in password_hash


# --- with CSRF protection on, as in production ----------------------------------
CSRF_FIELD = re.compile(r'name="csrf_token"[^>]*value="([^"]+)"')


def test_every_form_carries_a_csrf_token(served_app):
    """The suite runs with CSRF off, which would hide a form that forgot it -
    and that form would then fail for real, in production only."""
    served_app.config["WTF_CSRF_ENABLED"] = True
    their_id = add_admin(served_app)
    client = served_app.test_client()
    token = CSRF_FIELD.search(client.get("/login").data.decode()).group(1)
    assert client.post(
        "/login", data={"username": "office", "password": PASSWORD, "csrf_token": token}
    ).status_code == 302

    for url in ("/admin/administrators", f"/admin/administrators/{their_id}"):
        body = client.get(url).data.decode()
        forms = re.findall(r'<form method="post".*?</form>', body, flags=re.S)
        assert forms, url
        for form in forms:
            assert 'name="csrf_token"' in form, f"a form on {url} has no CSRF token"

    # And the token is actually accepted: disable jsmith for real.
    body = client.get(f"/admin/administrators/{their_id}").data.decode()
    token = CSRF_FIELD.search(body).group(1)
    assert client.post(f"/admin/administrators/{their_id}/disable").status_code == 400
    assert client.post(
        f"/admin/administrators/{their_id}/disable", data={"csrf_token": token}
    ).status_code == 302
    assert find(served_app, "jsmith")[2] is False
