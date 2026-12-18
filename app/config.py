"""Application configuration, driven entirely by environment variables."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from urllib.parse import quote_plus

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / ".env")


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


_PEM_HEADER = "-----BEGIN"


def _certificate_text(raw: str) -> str:
    """Normalise a certificate that arrived through an environment variable.

    Three shapes turn up in the wild and all three have to work, because
    getting this wrong fails at the TLS handshake with an error that says
    nothing about the certificate being malformed:

    * proper PEM, pasted straight from the provider's control panel;
    * PEM whose newlines have been flattened to the literal two characters
      ``\\n``, which is what happens when a multi-line value is pasted into a
      single-line config field;
    * base64 of the whole PEM file, which is how some platforms hand a
      certificate to an application (DigitalOcean App Platform's ``CA_CERT``
      binding among them).
    """
    text = raw.strip()
    if _PEM_HEADER not in text:
        # No header at all: assume the whole file has been base64-encoded.
        # Left alone if it will not decode, so a malformed value still reaches
        # the ssl module and is reported there rather than silently emptied.
        import base64
        import binascii

        try:
            decoded = base64.b64decode(text, validate=True).decode("ascii")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            decoded = ""
        if _PEM_HEADER in decoded:
            text = decoded.strip()
    return text.replace("\\n", "\n").strip() + "\n"


class Config:
    """Base configuration shared by every environment."""

    SECRET_KEY = os.getenv("SECRET_KEY", "dev-only-insecure-key")

    # --- Database ---------------------------------------------------------
    MYSQL_HOST = os.getenv("MYSQL_HOST", "localhost")
    MYSQL_PORT = _int("MYSQL_PORT", 3306)
    MYSQL_USER = os.getenv("MYSQL_USER", "clocking")
    MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")
    MYSQL_DATABASE = os.getenv("MYSQL_DATABASE", "clocking")

    # TLS to the database. "" means "decide from the host" - see mysql_ssl_mode.
    MYSQL_SSL_MODE = (os.getenv("MYSQL_SSL_MODE") or "").strip().lower()
    # Path to the CA certificate that signed the database server's certificate.
    # A relative path is resolved against the project root, so a cert committed
    # to the repository works the same on Windows and on a platform dyno.
    MYSQL_SSL_CA = (os.getenv("MYSQL_SSL_CA") or "").strip()
    # The same certificate as PEM text rather than a path. Managed providers
    # hand you the certificate in their control panel, and a platform with
    # config vars and no persistent filesystem (Heroku, Render, Fly) has
    # nowhere to put a file - so this pastes straight into a config var. It is
    # a public certificate, not a secret.
    MYSQL_SSL_CA_PEM = (os.getenv("MYSQL_SSL_CA_PEM") or "").strip()
    # Last resort: a certificate committed to the repository at this path is
    # used when neither of the above is set. Every managed provider hands you
    # one file, so dropping it here makes the deployment work from the code
    # alone - no environment variable to remember on a platform whose console
    # is a different place from .env, and no way for the two to drift apart.
    MYSQL_SSL_CA_BUNDLED = str(BASE_DIR / "certs" / "ca-certificate.crt")

    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # --- Face models ------------------------------------------------------
    MODEL_DIR = BASE_DIR / "models"
    FACE_DETECTOR_MODEL = MODEL_DIR / "face_detection_yunet_2023mar.onnx"
    FACE_RECOGNISER_MODEL = MODEL_DIR / "face_recognition_sface_2021dec.onnx"

    # --- Recognition tuning ----------------------------------------------
    # --- fingerprint readers that hand back a template for us to match ----
    # "simulator" needs no hardware and is what the test suite uses. Set this to
    # the vendor driver once the reader is on the desk.
    FINGERPRINT_DRIVER = os.getenv("FINGERPRINT_DRIVER", "simulator")
    # Scores run 0..1. As with faces, a match must clear the threshold *and*
    # beat the runner-up by the margin, so two similar fingers refuse rather
    # than guess - clocking the wrong person is worse than asking again.
    FINGERPRINT_MATCH_THRESHOLD = _float("FINGERPRINT_MATCH_THRESHOLD", 0.60)
    FINGERPRINT_MATCH_MARGIN = _float("FINGERPRINT_MATCH_MARGIN", 0.05)
    FINGERPRINT_ENROL_SAMPLES = _int("FINGERPRINT_ENROL_SAMPLES", 3)

    FACE_MATCH_THRESHOLD = _float("FACE_MATCH_THRESHOLD", 0.40)
    FACE_MATCH_MARGIN = _float("FACE_MATCH_MARGIN", 0.05)
    # 55px is evidence-based, not a guess: measured on real photos, a face is
    # still matched at ~0.92 cosine (against ~0.10 for a different person) down
    # to about 47px wide, and YuNet still detects at 30px. 55 leaves headroom
    # for a soft webcam frame while roughly halving the distance limit that an
    # 80px floor imposed. Check yours on the Camera check page.
    FACE_MIN_PIXELS = _int("FACE_MIN_PIXELS", 55)
    FACE_MIN_SHARPNESS = _float("FACE_MIN_SHARPNESS", 45.0)
    # Detection range scales directly with this: a face 40px wide in a 640px
    # frame is 60px in a 960px one. Detection costs about 28ms at 960 against
    # 11ms at 640 - irrelevant next to the frame capture time, so the pixels buy
    # range almost for free. Must be >= CAPTURE_MAX_WIDTH to be of any use.
    FACE_DETECT_MAX_SIDE = _int("FACE_DETECT_MAX_SIDE", 960)
    FACE_DETECT_CONFIDENCE = _float("FACE_DETECT_CONFIDENCE", 0.85)

    SCAN_FRAMES = _int("SCAN_FRAMES", 3)
    SCAN_MIN_AGREE = _int("SCAN_MIN_AGREE", 2)
    # In hands-free mode the nearest face must be this many times wider than the
    # next one for it to count as "the person at the kiosk".
    FACE_DOMINANT_RATIO = _float("FACE_DOMINANT_RATIO", 1.35)
    ENROL_MIN_SAMPLES = _int("ENROL_MIN_SAMPLES", 3)
    ENROL_MAX_SAMPLES = _int("ENROL_MAX_SAMPLES", 6)

    LIVENESS_REQUIRE_MOTION = _bool("LIVENESS_REQUIRE_MOTION", True)
    LIVENESS_MIN_MOTION = _float("LIVENESS_MIN_MOTION", 1.6)

    # --- Attendance rules -------------------------------------------------
    # Button presses only: guards against an accidental double-tap on Scan.
    # Short, because the buttons should otherwise toggle as readily as the
    # automatic path does. Hands-free entries ignore this entirely.
    CLOCK_COOLDOWN_SECONDS = _int("CLOCK_COOLDOWN_SECONDS", 5)
    # Every kiosk path (hands-free, buttons, keypad, fingerprint): a clock-out is
    # refused this soon after a clock-in, and the screen says "already clocked
    # in" instead. Without it, somebody still standing at the kiosk a few
    # seconds after clocking in was clocked straight back out. Office manual
    # entries are not affected. 0 switches the rule off.
    KIOSK_MIN_CLOCK_OUT_SECONDS = _int("KIOSK_MIN_CLOCK_OUT_SECONDS", 10)
    # A clock-in older than this is treated as a forgotten clock-out, so the
    # next scan clocks the person IN again rather than OUT - one missed scan no
    # longer flips every clocking after it. Separately, on a shift that does not
    # run overnight, a clock-in from an earlier day counts as forgotten however
    # few hours ago it was. The timesheet never pairs a clock-in and clock-out
    # further apart than this into one shift.
    MAX_SHIFT_HOURS = _float("MAX_SHIFT_HOURS", 16.0)
    TIMEZONE = os.getenv("TIMEZONE", "Europe/London")

    # --- Payroll ----------------------------------------------------------
    # Key for the encrypted hourly-rate columns (see services/payrates.py).
    # Generate one with "python -m flask --app run payroll-key". Required in
    # production, which refuses to start without it. Left blank elsewhere, a
    # key is derived from SECRET_KEY so the test database works out of the box.
    PAYROLL_KEY = os.getenv("PAYROLL_KEY", "")
    # Four-weekly payroll: the Monday period 1 of the payroll year starts on.
    # The master sheet counts 28-day periods from here to fill in "Period:".
    PAYROLL_PERIOD_1_START = os.getenv("PAYROLL_PERIOD_1_START", "2026-03-30")
    PAYROLL_PERIODS_PER_YEAR = _int("PAYROLL_PERIODS_PER_YEAR", 13)
    PAYROLL_COMPANY_NAME = os.getenv("PAYROLL_COMPANY_NAME", "Moduflex Ltd")

    # --- Dashboard --------------------------------------------------------
    # The office dashboard reloads itself so a screen left open on it stays
    # current. Each reload re-reads the running payroll period, so raise this
    # if the page is left up all day on a slow connection. 0 turns it off.
    DASHBOARD_REFRESH_SECONDS = _int("DASHBOARD_REFRESH_SECONDS", 30)

    # --- Kiosk ------------------------------------------------------------
    KIOSK_TOKEN = os.getenv("KIOSK_TOKEN", "")
    KIOSK_DEVICE_LABEL = os.getenv("KIOSK_DEVICE_LABEL", "Kiosk")
    # Let somebody clock by typing their payroll number, for when the camera
    # cannot see them - a plastered hand, a hood up in winter, a dusty lens, or
    # a new starter not yet enrolled.
    #
    # A payroll number is an IDENTIFIER, NOT A SECRET: it is printed on payslips
    # and known to colleagues, so anybody who knows a number can clock as that
    # person. Entries made this way are recorded with method "keypad" so the
    # office can see exactly which ones were typed rather than recognised. Turn
    # this off if that trade is not acceptable on your floor.
    KIOSK_KEYPAD_MODE = _bool("KIOSK_KEYPAD_MODE", True)

    # --- Hands-free (automatic) clocking ----------------------------------
    # The kiosk watches for a face and clocks people with no button press.
    KIOSK_AUTO_MODE = _bool("KIOSK_AUTO_MODE", True)
    # Seconds the on-screen countdown runs before an automatic entry is
    # committed, giving somebody who only walked past a chance to cancel.
    # 0 commits immediately.
    AUTO_CONFIRM_SECONDS = _int("AUTO_CONFIRM_SECONDS", 2)
    # Whoever is recognised is clocked to the opposite of their current state.
    # Somebody who has just clocked is then not offered another automatic entry
    # until they have left the camera's view: standing at the kiosk after
    # clocking IN never turns into a "Clocking OUT" countdown. This is always
    # on, held per person (so a queue still moves), and enforced by the kiosk
    # page; the server separately refuses a clock-out within
    # KIOSK_MIN_CLOCK_OUT_SECONDS of a clock-in. A confirmation token is single
    # use, which handles replays without also blocking genuine clocking.
    #
    # (It used to be optional, as AUTO_REQUIRE_DEPARTURE, and off by default.
    # Off meant a person still at the kiosk ten seconds after clocking in was
    # offered a clock-out, so the setting was removed; an old .env line for it
    # is ignored.)
    #
    # How long the scene must read empty for a departure to count. Long enough
    # not to be triggered by somebody shifting their weight, short enough that
    # stepping aside and back is not a chore.
    AUTO_DEPARTURE_MS = _int("AUTO_DEPARTURE_MS", 900)
    # Where the camera can never see an empty scene (a doorway that is never
    # clear, a poster it keeps seeing), somebody held back counts as gone once
    # they have gone unrecognised for this many seconds. Counted from when they
    # were last recognised, so a person still standing there is never released
    # by it. Without it, someone who left through a never-empty scene could not
    # clock again. 0 relies on departure alone.
    AUTO_REARM_SECONDS = _int("AUTO_REARM_SECONDS", 30)
    # While latched, ask the server every so often whether anybody is still in
    # front of the camera.
    #
    # The browser's grey-difference presence check is a crude signal: one global
    # threshold against a reference image. It copes well with somebody walking in
    # (a large change) and badly with the marginal cases - a person in dark
    # clothing, a doorway that never fully clears, a queue at shift change where
    # the scene is never empty between two people. Relying on it alone is what
    # made clocking work on the way in but behave unpredictably afterwards.
    #
    # The face detector, by contrast, knows for certain whether a face is there
    # and whose it is. So it becomes the authority: the kiosk re-arms as soon as
    # the server reports no face, or reports somebody different. Costs one small
    # request every AUTO_LATCHED_POLL_MS while latched, and nothing at all once
    # the scene is quiet.
    AUTO_LATCHED_POLL_MS = _int("AUTO_LATCHED_POLL_MS", 1500)
    # Slow safety poll for when the presence check says "empty" but somebody is
    # actually standing there - low contrast, an odd camera angle, a threshold
    # set too high. Without it, a person the presence check cannot see is never
    # clocked at all and there is nothing on screen to say why. Set 0 to disable
    # and trust the presence check completely.
    AUTO_IDLE_POLL_MS = _int("AUTO_IDLE_POLL_MS", 4000)
    # How often the kiosk runs recognition once it thinks somebody is there.
    AUTO_POLL_MS = _int("AUTO_POLL_MS", 600)
    # How often it checks whether anybody has arrived (browser-side, cheap).
    AUTO_PRESENCE_MS = _int("AUTO_PRESENCE_MS", 200)
    # Mean grey-level difference from the empty-scene reference that counts as
    # "somebody is standing there". Raise it if the kiosk scans at shadows.
    AUTO_PRESENCE_THRESHOLD = _float("AUTO_PRESENCE_THRESHOLD", 7.0)
    # Frames per hands-free identification, and the gap between them. Two frames
    # is the minimum the liveness check can work with, and capture time is the
    # single largest component of "how long until my name appears" - three frames
    # at 320ms cost 640ms before the request even left the browser.
    AUTO_SCAN_FRAMES = _int("AUTO_SCAN_FRAMES", 2)
    # Do not shorten this much: the liveness check needs enough time between
    # frames for a real face to change measurably. Too short and live people get
    # rejected as photographs.
    AUTO_FRAME_GAP_MS = _int("AUTO_FRAME_GAP_MS", 300)
    # Width the browser downscales frames to before upload. This, not the server,
    # was the real limit on detection range: the server never saw more detail
    # than this however high FACE_DETECT_MAX_SIDE was set.
    CAPTURE_MAX_WIDTH = _int("CAPTURE_MAX_WIDTH", 960)

    # --- Uploads / limits -------------------------------------------------
    # A scan posts a handful of JPEG frames; 12 MB is generous headroom.
    MAX_CONTENT_LENGTH = 12 * 1024 * 1024
    # Hands-free mode polls while somebody is standing there, so this ceiling
    # is well above a press-to-scan kiosk's needs. It still caps a runaway
    # client or anything else on the network hammering the endpoint.
    RECOGNISE_RATE_LIMIT = _int("RECOGNISE_RATE_LIMIT", 150)
    RECOGNISE_RATE_WINDOW = _int("RECOGNISE_RATE_WINDOW", 60)
    LOGIN_RATE_LIMIT = _int("LOGIN_RATE_LIMIT", 10)
    LOGIN_RATE_WINDOW = _int("LOGIN_RATE_WINDOW", 300)

    # --- Running behind a reverse proxy -----------------------------------
    # How many proxies sit in front of this app. 0 means none, and the
    # X-Forwarded-* headers are ignored - the right answer on the office LAN,
    # where anything on the network could otherwise send those headers and
    # claim to be somebody else.
    #
    # Set this to 1 on a hosting platform (DigitalOcean App Platform, Heroku,
    # Render), where every request arrives through the platform's load
    # balancer. Without it the app sees the *balancer's* address as the client
    # address, which breaks two things quietly:
    #
    #   * Flask-Login's "strong" session protection ties the session to the
    #     client address, and the balancer's address varies between requests -
    #     so signing in succeeds and the very next page throws you back to the
    #     login form with no error shown;
    #   * the login rate limit is keyed on the client address, so every user
    #     shares one bucket and ten fumbled passwords lock out the whole
    #     company for five minutes.
    TRUSTED_PROXY_COUNT = _int("TRUSTED_PROXY_COUNT", 0)

    # --- Session hardening ------------------------------------------------
    # Flask-Login ties a session to the client address and browser. On "strong"
    # it DESTROYS the session the moment either appears to change, and the user
    # lands back on the login form with no error shown - which looks exactly
    # like the password having been rejected. Behind a load balancer, or on a
    # phone moving between wifi and mobile data, that address changes for
    # entirely innocent reasons. "basic" marks such a session stale instead of
    # destroying it; the signed HttpOnly/Secure/SameSite cookie and the CSRF
    # token are what actually keep the session honest. Flask-Login reads this
    # config key itself.
    SESSION_PROTECTION = (os.getenv("SESSION_PROTECTION") or "basic").strip().lower()
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = False  # switched on in ProductionConfig
    REMEMBER_COOKIE_HTTPONLY = True
    PERMANENT_SESSION_LIFETIME = 60 * 60 * 12

    LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

    #: Where MYSQL_SSL_CA_PEM was written, so it is written once per process.
    _ca_pem_file: str | None = None

    @property
    def SQLALCHEMY_DATABASE_URI(self) -> str:  # noqa: N802 - Flask config name
        return (
            f"mysql+pymysql://{quote_plus(self.MYSQL_USER)}:"
            f"{quote_plus(self.MYSQL_PASSWORD)}@{self.MYSQL_HOST}:{self.MYSQL_PORT}/"
            f"{self.MYSQL_DATABASE}?charset=utf8mb4"
        )

    @property
    def mysql_ssl_mode(self) -> str:
        """One of "disabled", "required" or "verify-identity".

        Defaults by host: a database on this machine needs no TLS, but anything
        reached over a network does - and a managed database (DigitalOcean, RDS,
        Azure) is reached across the public internet. Face templates are
        biometric data, so shipping them unencrypted is not an option.
        """
        if self.MYSQL_SSL_MODE in {"disabled", "required", "verify-identity"}:
            return self.MYSQL_SSL_MODE
        return "disabled" if self.MYSQL_HOST in self.LOCAL_HOSTS else "verify-identity"

    @property
    def mysql_ca_file(self) -> str:
        """The CA certificate as a path on disk, or "" if none was configured.

        Accepts either a path (``MYSQL_SSL_CA``) or the certificate text
        (``MYSQL_SSL_CA_PEM``); the text is written to a temporary file once per
        process, because PyMySQL and the ssl module both want a filename. If
        neither is set, a certificate committed at ``MYSQL_SSL_CA_BUNDLED`` is
        used - see that attribute for why.
        """
        if self.MYSQL_SSL_CA:
            # An absolute path is passed through exactly as given; only a
            # relative one is anchored, so nothing already working changes.
            if Path(self.MYSQL_SSL_CA).is_absolute():
                return self.MYSQL_SSL_CA
            return str(BASE_DIR / self.MYSQL_SSL_CA)

        if not self.MYSQL_SSL_CA_PEM:
            bundled = self.MYSQL_SSL_CA_BUNDLED
            if bundled and Path(bundled).is_file():
                return bundled
            return ""

        cached = Config._ca_pem_file
        if cached is not None and Path(cached).is_file():
            return cached
        handle = tempfile.NamedTemporaryFile(
            mode="w", suffix=".crt", prefix="mysql-ca-", delete=False, encoding="ascii"
        )
        with handle:
            handle.write(_certificate_text(self.MYSQL_SSL_CA_PEM))
        Config._ca_pem_file = handle.name
        return handle.name

    @property
    def mysql_connect_args(self) -> dict:
        """PyMySQL connect arguments implementing :attr:`mysql_ssl_mode`.

        Only these exact options actually negotiate TLS. Several plausible
        alternatives - ``ssl={}``, ``ssl_verify_cert=False``,
        ``ssl_disabled=False`` - connect in *plaintext* while looking as though
        they enabled encryption, so do not "simplify" this without checking
        ``SHOW STATUS LIKE 'Ssl_version'`` on a real connection afterwards.
        """
        mode = self.mysql_ssl_mode
        if mode == "disabled":
            return {}

        args: dict = {"ssl": {"ssl": True}}
        if mode == "verify-identity":
            args["ssl_verify_cert"] = True
            args["ssl_verify_identity"] = True
            # Without a CA, PyMySQL verifies against the operating system trust
            # store, which does not contain the private CA a managed database
            # (DigitalOcean, RDS, Azure) signs its certificate with - so the
            # handshake fails with "self-signed certificate in certificate
            # chain". See mysql_ca_file for the two ways of supplying it.
            ca_file = self.mysql_ca_file
            if ca_file:
                args["ssl_ca"] = ca_file
        return args

    @property
    def SQLALCHEMY_ENGINE_OPTIONS(self) -> dict:  # noqa: N802 - Flask config name
        options: dict = {
            # Long-lived kiosks sit idle overnight; recycle before the server's
            # wait_timeout drops the connection underneath us. Managed databases
            # often use a much shorter timeout than MySQL's 8-hour default.
            "pool_pre_ping": True,
            "pool_recycle": 3600,
        }
        if self.SQLALCHEMY_DATABASE_URI.startswith("mysql"):
            connect_args = self.mysql_connect_args
            if connect_args:
                options["connect_args"] = connect_args
        return options


#: The development database: a local SQLite file, so testing at a desk can never
#: write clockings into the live database. Override with DEV_DATABASE_URI.
DEV_DATABASE_FILE = BASE_DIR / "instance" / "dev.sqlite3"


class DevelopmentConfig(Config):
    """``python run.py`` and the office scripts without ``--live``.

    Deliberately *not* the MySQL database in .env: that is the live one, and a
    test clocking made from a desk lands in real timesheets and real payroll.
    Only ``wsgi.py`` (the production server) and ``--live`` reach MySQL.
    """

    DEBUG = True

    @property
    def SQLALCHEMY_DATABASE_URI(self) -> str:  # noqa: N802 - Flask config name
        configured = (os.getenv("DEV_DATABASE_URI") or "").strip()
        if configured:
            return configured
        DEV_DATABASE_FILE.parent.mkdir(parents=True, exist_ok=True)
        return f"sqlite:///{DEV_DATABASE_FILE.as_posix()}"


class ProductionConfig(Config):
    DEBUG = False
    SESSION_COOKIE_SECURE = True


class TestConfig(Config):
    TESTING = True
    WTF_CSRF_ENABLED = False
    KIOSK_TOKEN = "test-kiosk-token"
    SECRET_KEY = "test-secret-key"

    @property
    def SQLALCHEMY_DATABASE_URI(self) -> str:  # noqa: N802 - Flask config name
        return os.getenv("TEST_DATABASE_URI", "sqlite+pysqlite:///:memory:")


CONFIGS = {
    "development": DevelopmentConfig,
    "production": ProductionConfig,
    "testing": TestConfig,
}


def get_config(name: str | None = None) -> Config:
    """Return a config instance for *name*, falling back to FLASK_ENV."""
    key = (name or os.getenv("FLASK_ENV") or "development").strip().lower()
    return CONFIGS.get(key, DevelopmentConfig)()


def describe_database(uri: str) -> str:
    """One line saying which database *uri* is, password left out.

    Printed by the office scripts and logged at start-up, so nobody has to
    guess whether what they are about to do touches live data.
    """
    if uri.startswith("sqlite"):
        location = uri.split("///", 1)[-1] or "memory"
        return f"test database (SQLite file {location})"
    from sqlalchemy.engine import make_url

    url = make_url(uri)
    return f"{url.get_backend_name()} database {url.database} on {url.host}"
