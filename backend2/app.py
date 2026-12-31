"""Flask entrypoint. Run from the backend2 folder:  python app.py"""
import hmac
import logging
import os

from dotenv import load_dotenv
from flask import Flask, jsonify, request

from api.jobs import JobManager
from api.routes import routes

load_dotenv()
logger = logging.getLogger("agentforge.app")


def _install_guards(app: Flask) -> None:
    """Optional shared-token auth, body-size cap, JSON errors, security headers.

    Set AGENTFORGE_API_TOKEN to require `Authorization: Bearer <token>` (or
    `X-API-Token: <token>`) on every /api/* route. When unset the API stays
    open (local single-user mode) and a warning is logged — never rely on
    that for a network-exposed deployment.
    """
    app.config["MAX_CONTENT_LENGTH"] = int(os.getenv("MAX_REQUEST_BYTES", str(256 * 1024)))

    token = os.getenv("AGENTFORGE_API_TOKEN", "").strip()

    @app.before_request
    def _require_token():
        if request.method == "OPTIONS" or request.path == "/health":
            return None
        if not token:
            return None
        supplied = request.headers.get("X-API-Token", "")
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip() or supplied
        if not hmac.compare_digest(supplied, token):
            return jsonify({"error": "Unauthorized. A valid API token is required."}), 401
        return None

    if not token:
        logger.warning(
            "AGENTFORGE_API_TOKEN is not set: the API is UNAUTHENTICATED. "
            "Set it before exposing this server to any network."
        )

    @app.errorhandler(500)
    def _json_500(_exc):
        logger.exception("Unhandled error on %s %s", request.method, request.path)
        return jsonify({"error": "Internal server error."}), 500

    @app.errorhandler(413)
    def _json_413(_exc):
        return jsonify({"error": "Request body too large."}), 413

    @app.after_request
    def _security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        return resp


def create_app(job_manager: JobManager | None = None) -> Flask:
    app = Flask(__name__)
    _install_guards(app)

    manager = job_manager or JobManager(os.getenv("OUTPUT_DIR", "generated_projects_api"))
    if job_manager is None:
        from api.persistence import attach_supabase

        attach_supabase(manager)  # history survives restarts when Supabase is configured
    app.config["JOB_MANAGER"] = manager

    # --- CORS ---------------------------------------------------------------
    # Built-in origins are ALWAYS allowed; CORS_ORIGINS env only *adds* to
    # them (union, never replacement). Previously the env var replaced the
    # defaults wholesale, so a stale Render value (an old Vercel preview
    # origin) silently locked the production frontend out.
    from flask_cors import CORS  # fail fast at startup if missing in prod

    default_origins = [
        "http://localhost:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:5174",
        "https://agent-forge-sigma-five.vercel.app",
    ]

    def _clean(origin: str) -> str:
        return origin.strip().strip('"').strip("'").rstrip("/")

    env_origins = [_clean(o) for o in os.getenv("CORS_ORIGINS", "").split(",")]
    origins = list(dict.fromkeys(o for o in default_origins + env_origins if o))

    CORS(
        app,
        resources={r"/*": {"origins": origins}},
        methods=["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"],
        allow_headers=["Authorization", "Content-Type", "X-API-Token"],
        expose_headers=["Content-Disposition"],
        max_age=600,
    )
    logger.info("CORS allowed origins: %s", ", ".join(origins))

    app.register_blueprint(routes)
    return app


app = create_app() if os.getenv("CREATE_APP_ON_IMPORT", "1") == "1" else None


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    (app or create_app()).run(
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
        debug=os.getenv("FLASK_DEBUG", "0") == "1",
    )
