"""Database TLS configuration.

Getting this wrong is silent: several plausible PyMySQL option combinations
connect in plaintext while looking as though they enabled encryption. These tests
pin down the exact arguments that were verified against a real server.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import BASE_DIR, Config


def _config(**overrides) -> Config:
    """A Config holding *overrides* and nothing else that touches the database.

    Config reads .env when it is imported, so a developer with a real
    MYSQL_SSL_CA on their machine - which is exactly what a deployment against a
    managed database needs - would otherwise see these tests fail locally and
    pass in CI. Every test below states the settings it cares about, so start
    from the blank defaults rather than from whatever .env happens to hold.
    """
    config = Config()
    for key in (
        "MYSQL_SSL_MODE",
        "MYSQL_SSL_CA",
        "MYSQL_SSL_CA_PEM",
        # Cleared too, or every test would pick up the certificate this
        # repository actually ships and none of them would test what it says.
        "MYSQL_SSL_CA_BUNDLED",
    ):
        setattr(config, key, "")
    config.MYSQL_HOST = "localhost"
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


# --- choosing a mode ----------------------------------------------------------
@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "::1"])
def test_a_local_database_needs_no_tls(host):
    assert _config(MYSQL_HOST=host, MYSQL_SSL_MODE="").mysql_ssl_mode == "disabled"


@pytest.mark.parametrize(
    "host",
    [
        "db.example.com",
        "moduflex-do-user-1234-0.a.db.ondigitalocean.com",
        "10.0.0.15",
    ],
)
def test_a_remote_database_defaults_to_full_verification(host):
    """The default must be safe: biometric data must not cross a network in clear."""
    assert _config(MYSQL_HOST=host, MYSQL_SSL_MODE="").mysql_ssl_mode == "verify-identity"


def test_an_explicit_mode_is_respected():
    assert _config(MYSQL_HOST="db.example.com", MYSQL_SSL_MODE="required").mysql_ssl_mode == (
        "required"
    )
    assert _config(MYSQL_HOST="localhost", MYSQL_SSL_MODE="verify-identity").mysql_ssl_mode == (
        "verify-identity"
    )


def test_a_nonsense_mode_falls_back_to_the_safe_default():
    assert _config(MYSQL_HOST="db.example.com", MYSQL_SSL_MODE="sort-of").mysql_ssl_mode == (
        "verify-identity"
    )


# --- the connect arguments ----------------------------------------------------
def test_disabled_sends_no_ssl_arguments():
    assert _config(MYSQL_HOST="localhost", MYSQL_SSL_MODE="").mysql_connect_args == {}


def test_required_uses_the_form_that_actually_negotiates_tls():
    """Regression guard: ssl={} and ssl_verify_cert=False stay PLAINTEXT.

    Verified against MySQL 8.4 - only the nested truthy dict turns TLS on.
    """
    args = _config(MYSQL_HOST="db.example.com", MYSQL_SSL_MODE="required").mysql_connect_args
    assert args == {"ssl": {"ssl": True}}
    assert args["ssl"], "an empty ssl dict silently disables TLS"


def test_verify_identity_checks_certificate_and_hostname():
    args = _config(
        MYSQL_HOST="db.example.com", MYSQL_SSL_MODE="verify-identity"
    ).mysql_connect_args
    assert args["ssl"] == {"ssl": True}
    assert args["ssl_verify_cert"] is True
    assert args["ssl_verify_identity"] is True
    assert "ssl_ca" not in args


def test_a_ca_certificate_is_passed_through_when_given():
    args = _config(
        MYSQL_HOST="db.example.com",
        MYSQL_SSL_MODE="verify-identity",
        MYSQL_SSL_CA="C:/certs/ca-certificate.crt",
    ).mysql_connect_args
    assert args["ssl_ca"] == "C:/certs/ca-certificate.crt"


# --- supplying the CA a managed database signs with ---------------------------
# Without one of these, verify-identity checks the server against the machine's
# own trust store, which holds no managed provider's private CA - so the
# handshake fails with "self-signed certificate in certificate chain", and it
# fails on the first query rather than at start-up, surfacing as a 500 on the
# login page with nothing to connect it to the database configuration.
PEM = "-----BEGIN CERTIFICATE-----\nMIIBex\n-----END CERTIFICATE-----"


def _fresh(config: Config) -> Config:
    """Forget any certificate a previous test wrote; each process writes once."""
    Config._ca_pem_file = None
    return config


def test_a_relative_ca_path_is_anchored_to_the_project():
    """So a certificate committed to the repo works on a dyno and on Windows."""
    args = _config(
        MYSQL_HOST="db.example.com",
        MYSQL_SSL_MODE="verify-identity",
        MYSQL_SSL_CA="certs/do-ca.crt",
    ).mysql_connect_args

    assert Path(args["ssl_ca"]) == BASE_DIR / "certs" / "do-ca.crt"
    assert Path(args["ssl_ca"]).is_absolute()


def test_a_certificate_given_as_text_is_written_to_a_file():
    """Platforms with config vars and no filesystem paste the PEM instead."""
    config = _fresh(
        _config(
            MYSQL_HOST="db.example.com",
            MYSQL_SSL_MODE="verify-identity",
            MYSQL_SSL_CA_PEM=PEM,
        )
    )

    ca_file = Path(config.mysql_connect_args["ssl_ca"])

    assert ca_file.is_file()
    assert ca_file.read_text().strip() == PEM
    Config._ca_pem_file = None


def test_escaped_newlines_in_a_pasted_certificate_are_repaired():
    """A config var pasted carelessly arrives with literal backslash-n."""
    config = _fresh(
        _config(
            MYSQL_HOST="db.example.com",
            MYSQL_SSL_MODE="verify-identity",
            MYSQL_SSL_CA_PEM=PEM.replace("\n", "\\n"),
        )
    )

    text = Path(config.mysql_connect_args["ssl_ca"]).read_text()

    assert "\\n" not in text
    assert text.strip() == PEM
    Config._ca_pem_file = None


def test_a_base64_encoded_certificate_is_decoded():
    """Some platforms hand the certificate over base64-encoded, not as PEM.

    DigitalOcean App Platform's CA_CERT binding is one. Getting this wrong
    fails at the handshake with an error that says nothing about the
    certificate being unreadable.
    """
    import base64

    config = _fresh(
        _config(
            MYSQL_HOST="db.example.com",
            MYSQL_SSL_MODE="verify-identity",
            MYSQL_SSL_CA_PEM=base64.b64encode(PEM.encode()).decode(),
        )
    )

    assert Path(config.mysql_connect_args["ssl_ca"]).read_text().strip() == PEM
    Config._ca_pem_file = None


def test_an_unreadable_certificate_is_left_for_the_ssl_module_to_report():
    """Better a clear TLS error than a silently empty certificate file."""
    config = _fresh(
        _config(
            MYSQL_HOST="db.example.com",
            MYSQL_SSL_MODE="verify-identity",
            MYSQL_SSL_CA_PEM="not a certificate at all",
        )
    )

    written = Path(config.mysql_connect_args["ssl_ca"]).read_text()

    assert written.strip() == "not a certificate at all"
    Config._ca_pem_file = None


# --- the certificate committed to the repository ------------------------------
# The path and the PEM both live in the environment, and on a platform whose
# environment is edited in a web console rather than in .env that is one more
# thing to remember and one more place for the two to disagree. A certificate
# committed at certs/ca-certificate.crt needs neither.
def test_a_committed_certificate_is_used_when_nothing_else_is_configured(tmp_path):
    bundled = tmp_path / "ca-certificate.crt"
    bundled.write_text(PEM, encoding="ascii")

    args = _fresh(
        _config(
            MYSQL_HOST="db.example.com",
            MYSQL_SSL_MODE="verify-identity",
            MYSQL_SSL_CA_BUNDLED=str(bundled),
        )
    ).mysql_connect_args

    assert args["ssl_ca"] == str(bundled)


def test_a_missing_committed_certificate_is_not_passed_to_pymysql(tmp_path):
    """An ssl_ca naming a file that is not there fails before the handshake."""
    args = _fresh(
        _config(
            MYSQL_HOST="db.example.com",
            MYSQL_SSL_MODE="verify-identity",
            MYSQL_SSL_CA_BUNDLED=str(tmp_path / "nothing-here.crt"),
        )
    ).mysql_connect_args

    assert "ssl_ca" not in args


def test_the_environment_wins_over_the_committed_certificate(tmp_path):
    """So a rotated certificate can be supplied without a deploy."""
    bundled = tmp_path / "ca-certificate.crt"
    bundled.write_text(PEM, encoding="ascii")

    args = _fresh(
        _config(
            MYSQL_HOST="db.example.com",
            MYSQL_SSL_MODE="verify-identity",
            MYSQL_SSL_CA="C:/certs/newer.crt",
            MYSQL_SSL_CA_BUNDLED=str(bundled),
        )
    ).mysql_connect_args

    assert args["ssl_ca"] == "C:/certs/newer.crt"


def test_the_repository_ships_a_certificate_the_ssl_module_can_read():
    """Guards the file itself: a truncated paste fails only at the handshake."""
    import ssl

    bundled = Path(Config.MYSQL_SSL_CA_BUNDLED)
    if not bundled.is_file():
        pytest.skip("no certificate committed at certs/ca-certificate.crt")

    ssl.create_default_context(cafile=str(bundled))


def test_a_path_wins_over_pasted_text_when_both_are_set():
    args = _fresh(
        _config(
            MYSQL_HOST="db.example.com",
            MYSQL_SSL_MODE="verify-identity",
            MYSQL_SSL_CA="C:/certs/ca-certificate.crt",
            MYSQL_SSL_CA_PEM=PEM,
        )
    ).mysql_connect_args

    assert args["ssl_ca"] == "C:/certs/ca-certificate.crt"
    Config._ca_pem_file = None


def test_required_mode_ignores_a_ca_because_it_does_not_verify():
    """The documented escape hatch: encrypt, do not verify. Nothing to check."""
    args = _config(
        MYSQL_HOST="db.example.com",
        MYSQL_SSL_MODE="required",
        MYSQL_SSL_CA="C:/certs/ca-certificate.crt",
    ).mysql_connect_args

    assert args == {"ssl": {"ssl": True}}
    assert "ssl_ca" not in args


# --- engine options -----------------------------------------------------------
def test_engine_options_carry_the_ssl_arguments_for_mysql():
    options = _config(MYSQL_HOST="db.example.com", MYSQL_SSL_MODE="").SQLALCHEMY_ENGINE_OPTIONS
    assert options["pool_pre_ping"] is True
    assert options["connect_args"]["ssl_verify_identity"] is True


def test_engine_options_omit_ssl_for_a_local_database():
    options = _config(MYSQL_HOST="localhost", MYSQL_SSL_MODE="").SQLALCHEMY_ENGINE_OPTIONS
    assert "connect_args" not in options


def test_sqlite_never_receives_mysql_connect_arguments():
    """The test suite runs on SQLite, which would reject PyMySQL's ssl kwargs."""
    from app.config import TestConfig

    options = TestConfig().SQLALCHEMY_ENGINE_OPTIONS
    assert "connect_args" not in options


def test_password_with_special_characters_is_url_encoded():
    uri = _config(MYSQL_PASSWORD="p@ss:w/rd?#", MYSQL_HOST="db.example.com").SQLALCHEMY_DATABASE_URI
    assert "p%40ss%3Aw%2Frd%3F%23" in uri
    assert "p@ss:w/rd" not in uri


# --- the production start-up guard --------------------------------------------
def test_production_refuses_plaintext_to_a_remote_database(monkeypatch):
    """Nothing should be able to quietly ship biometric data in the clear."""
    from app import create_app
    from app.config import ProductionConfig

    settings = ProductionConfig()
    settings.SECRET_KEY = "a-real-secret-key-for-this-test"
    settings.KIOSK_TOKEN = "a-real-kiosk-token"
    settings.MYSQL_HOST = "db.example.com"
    settings.MYSQL_SSL_MODE = "disabled"

    with pytest.raises(RuntimeError, match="unencrypted"):
        create_app(settings)


def _production(**overrides):
    """Production settings that pass every start-up check unless overridden.

    PAYROLL_KEY is set explicitly so the result never depends on what happens
    to be in the developer's own .env.
    """
    from app.config import ProductionConfig
    from app.services.payrates import generate_key

    settings = ProductionConfig()
    settings.SECRET_KEY = "a-real-secret-key-for-this-test"
    settings.KIOSK_TOKEN = "a-real-kiosk-token"
    settings.PAYROLL_KEY = generate_key()
    settings.MYSQL_HOST = "db.example.com"
    settings.MYSQL_SSL_MODE = "verify-identity"
    for name, value in overrides.items():
        setattr(settings, name, value)
    return settings


def test_production_starts_when_the_link_is_encrypted():
    from app import create_app

    app = create_app(_production())
    assert app.config["MYSQL_SSL_MODE_EFFECTIVE"] == "verify-identity"
    # Cookies must be secure-only in production.
    assert app.config["SESSION_COOKIE_SECURE"] is True


def test_production_refuses_a_placeholder_secret():
    from app import create_app
    from app.config import ProductionConfig

    settings = ProductionConfig()
    settings.SECRET_KEY = "change-me-before-going-live"
    settings.KIOSK_TOKEN = "a-real-kiosk-token"
    settings.MYSQL_HOST = "localhost"

    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        create_app(settings)


# --- PAYROLL_KEY ----------------------------------------------------------------
@pytest.mark.parametrize("blank", ["", "   "])
def test_production_refuses_to_start_without_a_payroll_key(blank):
    """A derived key would blank every pay rate the day SECRET_KEY is changed."""
    from app import create_app

    with pytest.raises(RuntimeError, match="without PAYROLL_KEY") as refused:
        create_app(_production(PAYROLL_KEY=blank))
    # The message says how to make one, with a command that can actually run.
    assert "python -m flask --app run payroll-key" in str(refused.value)


def test_production_refuses_a_mistyped_payroll_key():
    """Caught at start-up, not when somebody first opens an employee's pay."""
    from app import create_app

    good = _production().PAYROLL_KEY
    with pytest.raises(RuntimeError, match="not a valid key"):
        create_app(_production(PAYROLL_KEY=good[:-6]))  # cut short when pasted


def test_the_key_command_works_before_any_key_exists(monkeypatch):
    """The how-to names the development app because production would refuse."""
    from cryptography.fernet import Fernet

    from app import create_app
    from app.config import DevelopmentConfig

    monkeypatch.setenv("DEV_DATABASE_URI", "sqlite+pysqlite:///:memory:")
    settings = DevelopmentConfig()
    settings.PAYROLL_KEY = ""

    app = create_app(settings)
    result = app.test_cli_runner().invoke(args=["payroll-key"])
    assert result.exit_code == 0, result.output

    line = next(ln for ln in result.output.splitlines() if ln.startswith("PAYROLL_KEY="))
    key = line.removeprefix("PAYROLL_KEY=")
    assert len(key) == 44 and key.endswith("=")
    Fernet(key.encode("ascii"))  # a key production will accept

    # ...and a production app given that key starts.
    assert create_app(_production(PAYROLL_KEY=key)).config["PAYROLL_KEY"] == key
