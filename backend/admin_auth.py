import hmac
import logging
import secrets
import threading
import time
from urllib.parse import urlparse

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, session, url_for
from markupsafe import Markup, escape
from werkzeug.security import check_password_hash

logger = logging.getLogger(__name__)

admin_auth_bp = Blueprint("admin_auth", __name__, url_prefix="/admin")

SESSION_USER_KEY = "admin_user"
CSRF_SESSION_KEY = "admin_csrf_token"
CSRF_FORM_FIELD = "csrf_token"
CSRF_HEADER = "X-CSRFToken"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
PUBLIC_ENDPOINTS = {"admin_auth.login"}
INSECURE_SECRET_KEYS = {"", "dev-secret"}

LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 15 * 60
_failed_logins = {}
_failed_logins_lock = threading.Lock()


def credentials_configured(app=None):
    config = (app or current_app).config
    return bool(config.get("ADMIN_PASSWORD_HASH") or config.get("ADMIN_PASSWORD"))


def verify_credentials(username, password):
    expected_username = current_app.config.get("ADMIN_USERNAME") or "admin"
    password_hash = current_app.config.get("ADMIN_PASSWORD_HASH")
    plain_password = current_app.config.get("ADMIN_PASSWORD")
    username_ok = hmac.compare_digest(username.encode(), expected_username.encode())
    if password_hash:
        password_ok = check_password_hash(password_hash, password)
    elif plain_password:
        password_ok = hmac.compare_digest(password.encode(), plain_password.encode())
    else:
        return False
    return username_ok and password_ok


def current_admin():
    return session.get(SESSION_USER_KEY)


def _clear_admin_session():
    session.pop(SESSION_USER_KEY, None)
    session.pop(CSRF_SESSION_KEY, None)


def csrf_token():
    token = session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


def csrf_input():
    return Markup(f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{escape(csrf_token())}">')


def _csrf_valid():
    expected = session.get(CSRF_SESSION_KEY)
    sent = request.form.get(CSRF_FORM_FIELD) or request.headers.get(CSRF_HEADER)
    return bool(expected and sent and hmac.compare_digest(expected, sent))


def _wants_json():
    return request.headers.get("X-Requested-With") == "fetch" or request.is_json


def _is_safe_next_url(next_url):
    if not next_url:
        return False
    parsed = urlparse(next_url)
    return not parsed.scheme and not parsed.netloc and next_url.startswith("/admin")


def _client_key():
    return request.remote_addr or "unknown"


def _recent_failures(key, now):
    attempts = [t for t in _failed_logins.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
    if attempts:
        _failed_logins[key] = attempts
    else:
        _failed_logins.pop(key, None)
    return attempts


def _login_blocked(key):
    with _failed_logins_lock:
        return len(_recent_failures(key, time.monotonic())) >= LOGIN_MAX_FAILURES


def _register_failure(key):
    with _failed_logins_lock:
        now = time.monotonic()
        _recent_failures(key, now)
        _failed_logins.setdefault(key, []).append(now)


def _clear_failures(key):
    with _failed_logins_lock:
        _failed_logins.pop(key, None)


def protect_admin_routes():
    if not request.path.startswith("/admin"):
        return None

    if request.method not in SAFE_METHODS and not _csrf_valid():
        if _wants_json():
            return jsonify({"error": "invalid csrf token"}), 400
        flash("Sessão expirada ou formulário inválido. Tente novamente.", "error")
        if not current_admin():
            return redirect(url_for("admin_auth.login"))
        referrer = urlparse(request.referrer or "")
        same_host = not referrer.netloc or referrer.netloc == request.host
        return redirect(referrer.path if same_host and _is_safe_next_url(referrer.path) else url_for("admin.index"))

    if request.endpoint in PUBLIC_ENDPOINTS or current_admin():
        return None

    if _wants_json():
        return jsonify({"error": "authentication required"}), 401
    next_url = request.full_path if request.query_string else request.path
    return redirect(url_for("admin_auth.login", next=next_url))


@admin_auth_bp.route("/login", methods=["GET", "POST"])
def login():
    next_url = request.values.get("next")
    if not _is_safe_next_url(next_url):
        next_url = url_for("admin.index")

    if current_admin():
        return redirect(next_url)

    configured = credentials_configured()
    status = 200
    if request.method == "POST":
        key = _client_key()
        if not configured:
            flash("Credenciais de admin não configuradas no servidor.", "error")
            status = 503
        elif _login_blocked(key):
            flash("Muitas tentativas de login. Aguarde alguns minutos.", "error")
            status = 429
        else:
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            if verify_credentials(username, password):
                _clear_failures(key)
                _clear_admin_session()
                session.permanent = True
                session[SESSION_USER_KEY] = username
                csrf_token()
                return redirect(next_url)
            _register_failure(key)
            logger.warning("Falha de login no painel admin (usuario=%r, ip=%s)", username, key)
            flash("Usuário ou senha inválidos.", "error")
            status = 401

    return render_template("admin/login.html", next_url=next_url, configured=configured), status


@admin_auth_bp.route("/logout", methods=["POST"])
def logout():
    _clear_admin_session()
    flash("Sessão encerrada.", "success")
    return redirect(url_for("admin_auth.login"))


def init_admin_auth(app, mode):
    if app.config.get("SECRET_KEY") in INSECURE_SECRET_KEYS:
        logger.warning(
            "SECRET_KEY ausente ou padrão; usando chave aleatória temporária. "
            "Defina SECRET_KEY para manter as sessões do painel entre reinícios."
        )
        app.config["SECRET_KEY"] = secrets.token_hex(32)
    if mode == "admin":
        app.config["SESSION_COOKIE_NAME"] = "tribble_admin_session"
    if not credentials_configured(app):
        logger.warning("ADMIN_PASSWORD/ADMIN_PASSWORD_HASH não definidos; login do painel admin está desativado.")

    app.register_blueprint(admin_auth_bp)
    app.before_request(protect_admin_routes)
    app.jinja_env.globals.update(csrf_token=csrf_token, csrf_input=csrf_input, current_admin=current_admin)
