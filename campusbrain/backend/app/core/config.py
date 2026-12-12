from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


# HS256 keys should carry at least 256 bits; 32 random URL-safe characters
# carry ~192, 43 carry 256. 32 is the floor that rejects human-chosen words.
MIN_JWT_SECRET_CHARS = 32
_KNOWN_PLACEHOLDER_SECRETS = frozenset({
    "dev_only_insecure_secret_change_me", "secret", "changeme", "your-secret-key",
})


class Settings(BaseSettings):
    # Discrete fields — used for self-hosted Postgres (dev, or the VPS path)
    # where there's no single connection string to hand around. Optional
    # (not required) because a Neon-style deploy sets DATABASE_URL instead
    # and never touches these; see database_url below for how the two combine.
    postgres_user: str = ""
    postgres_password: str = ""
    postgres_db: str = ""
    # Container-to-container traffic always uses Postgres's own port (5432),
    # not POSTGRES_PORT (that only maps the port for connections from the host).
    postgres_host: str = "postgres"
    postgres_internal_port: int = 5432

    # Set by Neon (or any managed Postgres that hands out one connection
    # string) — takes priority over the discrete fields above when present.
    # Needs an explicit alias: the property below is already named
    # `database_url`, so without this, pydantic-settings would map this field
    # to env var DATABASE_URL_RAW (its own uppercased name), not the
    # DATABASE_URL every managed Postgres provider actually sets.
    database_url_raw: str | None = Field(default=None, alias="DATABASE_URL")

    # HS256 key. Validated below (P1-13): the .env.example placeholder used to
    # boot fine, and a guessable key lets anyone mint an admin token.
    jwt_secret_key: str
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60

    # Machine-to-machine credential for read-only retrieval (/search only).
    #
    # Why this exists separately from JWT auth: the only credential this API
    # had was a human admin's email+password exchanged for a 60-minute token.
    # A service calling /search would have to store that password, re-login
    # hourly against a 5/min rate limiter, and would incidentally hold
    # document-UPLOAD rights it has no use for. Those are three different
    # problems, and all three come from using a human credential for a machine.
    #
    # Unset by default, which means the feature is OFF and existing deploys are
    # completely unaffected. Generate with: python -c "import secrets;
    # print(secrets.token_urlsafe(32))"
    service_api_key: str = ""
    # Which organization the global key resolves to.
    #
    # DEPRECATED (M-24): use per-org keys instead (POST /api/v1/service-keys,
    # or scripts/create_service_key.py). Each belongs to one org, has scopes
    # and can be revoked. This global key keeps working until it is unset.
    service_api_key_org_id: int = 1

    # M-25: a tool call or resource read on the MCP server (/mcp) is answered
    # with an error after this long, and its database statement is cancelled.
    mcp_tool_timeout_seconds: float = 20.0

    # Object storage — Supabase Storage's S3-compatible API in every
    # environment now (no more self-hosted MinIO container anywhere,
    # including dev; see backend/MIGRATION.md). storage_endpoint is the full
    # URL Supabase gives you (includes a path, e.g. .../storage/v1/s3), not
    # just a host:port — that's *why* this uses boto3 rather than the `minio`
    # package, whose endpoint parameter only accepts a bare hostname.
    storage_endpoint: str
    storage_region: str
    storage_access_key: str
    storage_secret_key: str
    storage_bucket_name: str = "documents"

    # Embedding provider. embedding_dim is authoritative for the Qdrant
    # collection size (vector_store reads it via the provider, not this field
    # directly) — change it together with embedding_model, never alone, or
    # vector_store's dimension-mismatch check will recreate every collection
    # for no reason.
    gemini_api_key: str = ""
    embedding_model: str = "gemini-embedding-001"
    embedding_dim: int = 768
    # Answer generation, same key. Deliberately NOT reusing llm_model below:
    # that one holds an OpenRouter model id ("openai/gpt-oss-20b:free") in
    # every existing deploy's environment, and reusing the name would have
    # meant every one of them sending an OpenRouter id to Gemini until someone
    # remembered to change it. A separate var makes the switch a code deploy
    # with nothing to update by hand.
    gemini_llm_model: str = "gemini-3.5-flash-lite"

    # Generation through campusai_llm (M-28). Defaults keep what the old
    # client sent: Gemini's own default temperature (1.0) and no output cap
    # (None = the model's limit), with the same 120 s timeout and 3 tries.
    llm_temperature: float = 1.0
    # Which RAG prompt answers are built with (services/prompt_templates.py):
    # v2 (default) or v3, which fences each passage as a <source> element (M-15).
    rag_prompt_version: str = "v2"
    llm_max_output_tokens: int | None = None
    llm_timeout_seconds: float = 120.0
    llm_retry_attempts: int = 3
    llm_retry_max_delay_seconds: float = 8.0
    # Consecutive transient failures that open a model's circuit, and how
    # long before one probe call is let through.
    llm_breaker_failures: int = 5
    llm_breaker_reset_seconds: float = 30.0
    # Optional second model, any catalogue name (campusai_llm/catalogue.json).
    # Tried when Gemini fails, and for a streamed answer only before the first
    # token. Blank = no fallback. For "openrouter", key and model default to
    # OPENROUTER_API_KEY and LLM_MODEL below.
    llm_fallback_provider: str = ""
    llm_fallback_model: str = ""
    llm_fallback_api_key: str = ""

    # Where vectors live: "qdrant" (default), or "pgvector" for this
    # application's own Postgres (Neon has the extension) with no Qdrant at
    # all. Switching moves nothing: missing vectors are embedded again from
    # the chunk text at start-up.
    vector_backend: Literal["qdrant", "pgvector"] = "qdrant"

    # Discrete host/port — self-hosted Qdrant (dev, or the VPS path), no auth.
    qdrant_host: str = "qdrant"
    qdrant_internal_port: int = 6333
    # Set for Qdrant Cloud — a full URL (e.g.
    # https://xxxx.aws.cloud.qdrant.io), takes priority over qdrant_host/
    # qdrant_internal_port above when present. qdrant_api_key is required
    # alongside it; Qdrant Cloud rejects unauthenticated requests.
    qdrant_url: str | None = None
    qdrant_api_key: str = ""

    # Reranking. Optional — unset means retrieval behaves exactly as before,
    # ordering purely by Reciprocal Rank Fusion.
    #
    # Worth having because the two retrieval arms rank on different, and
    # individually weak, evidence: embedding similarity across this corpus is
    # flat (every chunk scores 0.62-0.68 against a typical question, so the
    # ordering barely discriminates), and ts_rank has no IDF at all. A
    # cross-encoder reads the question and the chunk together and can tell
    # "lists three students at KlearNow" from "mentions KlearNow in a list of
    # 30 partners" — which neither arm can.
    #
    # v3 over v2-base-multilingual on measurement, not preference: ~0.4s vs
    # 1.4-6.2s, and it scores irrelevant chunks NEGATIVE (-0.12) rather than
    # merely lower (0.06), which makes the numbers interpretable.
    # Key: https://jina.ai/reranker (free tier).
    jina_api_key: str = ""
    rerank_model: str = "jina-reranker-v3"

    # Only read when LLM_FALLBACK_PROVIDER=openrouter (M-28): its free tier
    # caps at 50 requests per DAY, so it is a fallback, never the primary.
    openrouter_api_key: str = ""
    llm_model: str = "openai/gpt-oss-20b:free"

    # Query-embedding cache -- Upstash Redis's free-tier REST API (no TCP
    # client needed, no self-hosted Redis). Unset (the default) disables the
    # cache entirely: cache.py treats a missing URL as an always-miss, not an
    # error, so this feature is fully optional and every existing deploy is
    # unaffected until both are set.
    upstash_redis_rest_url: str = ""
    upstash_redis_rest_token: str = ""

    # Comma-separated list, e.g. "https://your-app.vercel.app,http://localhost:5173".
    # "*" (the default) is fine for local dev only — a split-origin deploy
    # (Vercel frontend, Render backend) needs the real Vercel origin here, or
    # every browser request the frontend makes gets blocked by CORS.
    cors_allowed_origins: str = "*"

    # Proxies that APPEND to X-Forwarded-For in front of the app (P1-16).
    # Rate limits key on the entry this many places from the right; see
    # core/client_ip.py. 1 = Render's edge. 0 = reached directly.
    trusted_proxy_hops: int = Field(default=1, ge=0, le=5)

    # DEBUG / INFO / WARNING. DEBUG is for short diagnostics only, e.g. the
    # TRUSTED_PROXY_HOPS check in DEPLOYMENT.md.
    log_level: str = Field(default="INFO", pattern=r"(?i)^(DEBUG|INFO|WARNING|ERROR)$")
    # Prometheus metrics on their OWN port (M-34), never the API's: reachable
    # inside the deployment's network, never published. 0 = off. Tracing is on
    # when OTEL_EXPORTER_OTLP_ENDPOINT is set (campusai_llm.telemetry).
    metrics_port: int = Field(default=0, ge=0, le=65535)

    # Database pool (M-36). Sync endpoints run on a threadpool of 40, and the
    # load test showed what happens when the pool is much smaller: at 100
    # users requests queue for a connection until pool_timeout and fail. Size
    # pool + overflow to the requests (and, in the agent, runs) expected at
    # once, within what the database allows. Defaults are the pre-M-36 values.
    db_pool_size: int = Field(default=5, ge=1, le=100)
    db_max_overflow: int = Field(default=10, ge=0, le=200)
    db_pool_timeout: float = Field(default=30.0, gt=0)

    # OCR for scanned PDF pages (PaddleOCR). Off by default: the production
    # image is built without it (Dockerfile WITH_OCR=false) because PaddlePaddle
    # alone takes most of a 512 MB free-tier instance. Turn on only in an image
    # built with WITH_OCR=true (docker compose dev does both). With it off, a
    # PDF's text pages still index and a PDF with no text layer at all fails
    # with a message saying so.
    ocr_enabled: bool = False

    @field_validator("jwt_secret_key")
    @classmethod
    def _jwt_secret_is_strong(cls, value: str) -> str:
        if value.strip() in _KNOWN_PLACEHOLDER_SECRETS or "change_me" in value or "changeme" in value:
            raise ValueError("JWT_SECRET_KEY is a placeholder. Generate one: "
                             'python -c "import secrets; print(secrets.token_urlsafe(48))"')
        if len(value) < MIN_JWT_SECRET_CHARS:
            raise ValueError(f"JWT_SECRET_KEY must be at least {MIN_JWT_SECRET_CHARS} characters.")
        return value

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.cors_allowed_origins.split(",") if o.strip()]

    @property
    def database_url(self) -> str:
        if self.database_url_raw:
            return self.database_url_raw
        return (
            f"postgresql+psycopg2://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_internal_port}/{self.postgres_db}"
        )


settings = Settings()
