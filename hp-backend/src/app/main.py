import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.router import api_v1_router
from app.config.settings import settings
from app.core.seeder import seed_database_if_empty
from app.database.mongodb import close_mongo_connection, connect_to_mongo, get_db
from app.errors import register_error_handlers
from app.observability import setup_observability, shutdown_observability
from app.observability.envelope_middleware import ResponseEnvelopeMiddleware
from app.observability.middleware import RequestLoggingMiddleware
from app.observability.tracing import instrument_app

# Called before anything else so that every log line from the imports below,
# the seeder and the retrieval worker goes through the configured formatter.
# Previously a bare basicConfig here emitted unstructured text: readable at a
# terminal, unqueryable in a log store, and with nothing tying a line to the
# request that produced it.
setup_observability()
logger = logging.getLogger(__name__)

# The placeholder shipped in .env.example. It is a non-empty string, so it
# passes a truthiness check and fails only at the API call - worth naming.
PLACEHOLDER_KEYS = ("your-azure-openai-api-key-here", "your-gemini-api-key-here")


def _log_readiness() -> None:
    """State what the app actually came up with, so a blank UI is diagnosable."""
    try:
        db = get_db()
        account = db["accounts"].find_one({}, {"_id": 1, "name": 1})
        if account:
            datasets = db["account_data_files"].count_documents(
                {"account_id": str(account["_id"]), "status": "active"})
            widgets = db["account_widgets"].count_documents(
                {"account_id": str(account["_id"])})
            logger.info("Ready: account %s (%s) with %d active dataset(s), %d widget(s).",
                        account["_id"], account.get("name", "?"), datasets, widgets)
        else:
            logger.warning("Ready, but no account exists. Every feature will render empty.")
    except Exception:
        logger.exception("Could not summarise startup state.")

    key = settings.llm_api_key
    if not key:
        logger.warning("%s is not set - AI-inferred layers will stay empty by "
                       "design. Deterministic widgets are unaffected.",
                       settings.llm_api_key_name)
    elif key in PLACEHOLDER_KEYS:
        logger.warning("%s is still the .env.example placeholder - AI generation "
                       "will fail at the API call.", settings.llm_api_key_name)
    else:
        logger.info("LLM: %s - chat %s, retrieval %s, embeddings %s",
                    settings.llm_provider, settings.chat_model,
                    settings.retrieval_model, settings.embedding_identity)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # A feature hidden in config/account_overrides.yaml under a misspelt key
    # would show the client what they asked us to hide. Refuse to start instead.
    from app.api.v1.feature_mapping import FEATURE_MAPPINGS
    from app.config import account_overrides
    account_overrides.validate_feature_keys(FEATURE_MAPPINGS)

    # Raises if the database is unreachable. Serving an app whose every query
    # will time out is worse than refusing to start: the old code caught this,
    # printed a notice, and left the UI blank with no working explanation.
    connect_to_mongo()

    # Refuse to start without a signing key rather than fail every sign-in.
    from app.core.security import ensure_signing_key
    ensure_signing_key()
    # Each logs and returns on failure: a missing index slows a query or
    # weakens a guarantee, which is no reason to refuse to start.
    from app.services import sessions, usage, users_admin
    users_admin.ensure_indexes(get_db())
    sessions.ensure_indexes(get_db())
    usage.ensure_indexes(get_db())
    try:
        seed_database_if_empty()
    except Exception:
        logger.exception("Seeding failed. Features that depend on seeded data "
                         "will render empty.")

    # The regeneration engine: one queue for every feature and every retrieval
    # index. It replaces the retrieval worker (index builds are nodes in the
    # same graph now - two workers building one LightRAG workspace from two
    # live event loops is exactly what LightRAG refuses) and the startup
    # scoring refresh (a scoring-config change moves the fingerprint of every
    # node that reads it, and the sweep regenerates those).
    #
    # Only where it is switched on (REGEN_WORKER_ENABLED / REGEN_SWEEP_ENABLED,
    # set by the compose files): a laptop pointed at a shared database must not
    # regenerate against it with different code. Adopting existing widgets is
    # idempotent and changes no content; it runs first so the engine starts
    # from what is already published instead of regenerating it.
    try:
        from app.services.regen import worker as regen_worker
        if regen_worker.worker_enabled():
            from app.services.regen import migrate as regen_migrate
            regen_migrate.run(get_db(), dry_run=False)
        regen_worker.start()
    except Exception:
        logger.exception("Regeneration engine did not start. Published widgets "
                         "are still served; nothing regenerates until it does.")

    # The chat's search index follows committed dashboards (rag/indexer.py).
    # Off unless RAG_INDEX_ENABLED=1, like the regen worker.
    try:
        from app.services.rag import indexer as rag_indexer
        rag_indexer.start()
    except Exception:
        logger.exception("Chat index updater did not start. The chat still answers "
                         "from the index as it is.")

    _log_readiness()
    yield

    try:
        from app.services.rag import indexer as rag_indexer
        rag_indexer.stop()
    except Exception:
        logger.exception("Chat index updater did not stop cleanly.")
    try:
        from app.services.regen import worker as regen_worker
        regen_worker.stop()
    except Exception:
        logger.exception("Regeneration worker did not stop cleanly.")
    close_mongo_connection()
    # Last: both exporters buffer, so the telemetry for the final requests
    # before a redeploy is only kept if they are flushed explicitly.
    shutdown_observability()


app = FastAPI(
    title="HP Account Intelligence API",
    description="Enterprise Account Intelligence Platform Backend",
    version="1.0.0",
    lifespan=lifespan
)

# Registered first, so it runs INNERMOST - closest to the route. It has to see
# the handler's own JSON body before anything else touches it, and it must not
# see the error bodies the exception handlers produce (those are already
# enveloped, and it skips 4xx/5xx for that reason).
app.add_middleware(ResponseEnvelopeMiddleware)

# Starlette runs middleware in reverse order of registration, so this must be
# added before CORS for CORS to be the outermost layer - otherwise a request
# rejected by CORS would never reach the logger, and an exception raised inside
# it would return a 500 without the CORS headers the browser needs to read it.
app.add_middleware(RequestLoggingMiddleware)

# CORS Middleware Setup
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # For local development
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # The frontend reads this off a failed response to show the id a user can
    # quote in a bug report. A cross-origin caller cannot see a header that is
    # not explicitly exposed, so without this it reads as undefined.
    # Content-Disposition carries an export's file name (GET /export).
    expose_headers=["X-Request-ID", "Content-Disposition"],
)

# After the middleware stack is assembled: the instrumentor wraps the app as it
# stands when called.
instrument_app(app)

# Every failure path - a raised APIError, a plain HTTPException, a schema
# validation failure, or an uncaught exception - is normalised into one JSON
# body here, with the request id attached so a user-reported failure has
# something to search the logs on. `detail` stays a plain string inside that
# body, so the frontend sites that render it directly keep working unchanged.
register_error_handlers(app)

app.include_router(api_v1_router)


@app.get("/health")
def health_check():
    return {"status": "ok", "app": "HP Account Intelligence Platform API"}
