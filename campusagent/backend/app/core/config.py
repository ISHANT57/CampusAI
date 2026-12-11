"""Application settings — the single source of truth for every tunable.

Fail-fast is the point. An agent holds four credentials (Gemini, OpenRouter,
Project 1, Tavily) and makes 10-15 LLM calls per run. Discovering a missing key
at step 7 means six calls already spent, a half-written trace, and an error
message pointing at the HTTP layer rather than the config. Pydantic validates
everything at import, so the process refuses to start instead.

Anything without a default is REQUIRED. That is deliberate: a secret with a
default is a secret that silently works in dev and silently fails in prod.
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ProviderName = Literal["gemini", "openrouter"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # Ignore unrelated variables in the environment rather than erroring.
        # Render injects its own (RENDER_*, PORT); a strict setting would make
        # the app refuse to boot on the platform it deploys to.
        extra="ignore",
    )

    # -- Database ------------------------------------------------------------
    # Scheme must be postgresql+psycopg:// (psycopg3). psycopg2 has no wheel on
    # modern Python and the two drivers are not interchangeable in the URL.
    # A SEPARATE database from Project 1's — two services, two datastores.
    database_url: str

    # -- LLM routing ---------------------------------------------------------
    # Frozen by the M0 evaluation. These are config, not constants, precisely
    # so the M0 finding can be applied (or reversed) without a code change —
    # which is the whole claim the provider abstraction makes.
    llm_primary_provider: ProviderName = "gemini"
    llm_fallback_provider: ProviderName = "openrouter"
    # Fail at start-up when the keys above are missing (the default, and what
    # a hosted deploy wants). False for an install that runs WITHOUT a
    # provider key on purpose (M-37 compose stack, backup drills, local
    # models only): trial runs are then refused per run with
    # `hosted_unconfigured`, and BYOK still works.
    require_provider_keys: bool = True

    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"

    openrouter_api_key: str = ""
    openrouter_model: str = "openai/gpt-oss-20b:free"
    # OpenRouter routes one model name across upstream hosts with different
    # quantisations. Unpinned, two identical requests can hit two different
    # machines — so measured reliability describes the routing lottery, not the
    # model. Off by default; see spike/PROVIDER_EVALUATION.md.
    openrouter_allow_fallbacks: bool = False

    llm_timeout: float = 90.0
    llm_max_output_tokens: int = 1024

    # -- Resilience (M-27, campusai_llm.resilience) --------------------------
    # Tries of one model call on a transient error (429, 5xx, timeout), with
    # backoff or the provider's Retry-After. A wait longer than the cap is not
    # taken: the call fails and the loop decides, inside the run's budget.
    llm_retry_attempts: int = Field(default=2, ge=1, le=5)
    llm_retry_max_delay_seconds: float = Field(default=8.0, ge=0)
    # Consecutive transient failures that open a provider's circuit, and how
    # long it stays open before one probe call. Per process; per credential.
    llm_breaker_failures: int = Field(default=5, ge=1)
    llm_breaker_reset_seconds: float = Field(default=30.0, gt=0)

    # -- Project 1 (Knowledge Service) ---------------------------------------
    # Consumed over HTTP only. P2 never touches P1's Postgres, Qdrant, or
    # object storage.
    #
    # No default URL. A default would be a hardcoded deployment target, and the
    # environment (local / staging / production) must be a configuration
    # choice, not a code choice. Missing = the app refuses to start, which is
    # better than silently pointing at the wrong knowledge base.
    knowledge_base_url: str
    knowledge_base_api_key: str = ""
    # M-25: how the knowledge tools reach CampusBrain. "rest" (default) uses
    # /api/v1/search and /documents; "mcp" uses its MCP server, same key.
    knowledge_transport: Literal["rest", "mcp"] = "rest"
    # M-26: "provenance" (default) lets web_read fetch only URLs from the
    # user's goal or a web_search result; "open" allows any public URL.
    web_egress_policy: Literal["provenance", "open"] = "provenance"
    knowledge_mcp_path: str = "/mcp"

    # Generous because Project 1 runs on Render's free tier, which spins down
    # after idle and can take ~50s to cold-start. A 20s timeout would make the
    # first search of the day fail every time. Paired with one retry in the
    # client, worst case is ~62s.
    knowledge_timeout: float = 30.0
    # How knowledge_search asks CampusBrain to rank. hybrid needs Brain to
    # embed the query (its embedding key); `keyword` works on a Brain without
    # one, such as the keyless compose stack (M-37) and the M-35/M-36 runs.
    knowledge_search_mode: Literal["hybrid", "keyword", "semantic"] = "hybrid"

    # -- Tools ---------------------------------------------------------------
    tavily_api_key: str = ""
    # Optional. When set, web_read scrapes via Firecrawl (renders JavaScript,
    # returns clean markdown) instead of the built-in raw-HTML fetcher. The
    # built-in path returns an empty shell on client-rendered sites like
    # sitare.org, which is the one URL a Sitare student is most likely to give.
    # Unset = built-in fetcher, no dependency, no third-party quota.
    firecrawl_api_key: str = ""

    # -- Run budget (M19) ----------------------------------------------------
    # Calibrated from M0's measured token and latency profile. Agent cost grows
    # super-linearly with step count: both the trace and the tool schemas are
    # re-sent on every turn.
    max_steps: int = Field(default=15, ge=1, le=100)
    max_tokens_per_run: int = Field(default=120_000, ge=1000)
    max_wall_clock_seconds: int = Field(default=300, ge=10)
    max_calls_per_tool: int = Field(default=4, ge=1)
    # USD per run. Only enforced for a model whose price is known (catalogue
    # `pricing`, or HOSTED_PRICE_* for the trial). Unset = no money ceiling;
    # the token ceiling still applies.
    max_cost_usd_per_run: Decimal | None = Field(default=None, gt=0)

    # -- Orchestration (M-21) -------------------------------------------------
    # Independent read-only tool calls the model asks for in ONE turn run at
    # the same time, up to this many. 1 = one call per turn, as before M-21.
    max_parallel_tool_calls: int = Field(default=4, ge=1, le=8)
    # Extra "look again" turns per run, triggered only by repeated tool
    # failures or an uncited answer (agent/reflection.py). 0 = never.
    max_reflections: int = Field(default=1, ge=0, le=3)
    # Transcript size, in characters, above which older tool results are
    # shortened (agent/context.py). ~4 characters per token.
    context_max_chars: int = Field(default=24_000, ge=4_000)
    # The most recent tool results are never shortened.
    context_keep_recent: int = Field(default=2, ge=1)
    # M-29: one tool result above this many (estimated) tokens reaches the
    # model as its opening and end with a note of the cut. The trace keeps it
    # whole. 0 = never cut.
    tool_output_max_tokens: int = Field(default=1_500, ge=0)
    # M-29: earlier goals and answers of the same session (same caller) given
    # to a follow-up run, newest whole, older folded into one line. 0 = off.
    session_history_max_tokens: int = Field(default=1_200, ge=0)
    session_history_runs: int = Field(default=10, ge=0, le=50)

    # -- Approval gates (M-23) ------------------------------------------------
    # A run paused for a person's approval that gets no decision within this
    # long is failed by the reaper.
    approval_timeout_seconds: int = Field(default=86_400, ge=60)

    # -- Admission control (M-16, core/run_slots.py) -------------------------
    # Runs executing at once in this process. Each holds a thread and a DB
    # connection (pool 5 + 15 overflow) for up to max_wall_clock_seconds;
    # 8 leaves the pool room for every other request.
    max_concurrent_runs: int = Field(default=8, ge=1, le=15)
    # Open SSE streams. Each polls the database once a second.
    max_streams_per_identity: int = Field(default=4, ge=1)
    max_streams_total: int = Field(default=100, ge=1)
    # The reaper also runs on this interval, not only at startup.
    reaper_interval_seconds: int = Field(default=300, ge=30)
    # Leases (M-35). Each process renews the heartbeat of the runs it is
    # executing every lease_renew_seconds, on its own task, however long the
    # current step takes. A running run whose heartbeat is older than
    # run_stale_after_seconds has lost its process (crash, OOM, SIGKILL) and
    # is resumed elsewhere. Before M-35 the heartbeat moved only when a step
    # finished, so this had to outlast the slowest step: 15 minutes stuck.
    lease_renew_seconds: int = Field(default=15, ge=1)
    run_stale_after_seconds: int = Field(default=120, ge=30)
    # Durable run queue (M-18). Runs beyond max_concurrent_runs wait in
    # Postgres instead of being refused; past this many waiting, new runs get
    # 503 busy. A run interrupted (deploy, crash) is resumed from its trace up
    # to run_max_attempts claims, then failed.
    max_queued_runs: int = Field(default=20, ge=0)
    run_max_attempts: int = Field(default=3, ge=1, le=10)
    # A queued run older than this is not started: whoever asked has long
    # gone, and running it would spend the hosted key on a goal nobody is
    # watching. The reaper fails it with a message saying so.
    queue_max_age_seconds: int = Field(default=3600, ge=60)
    # Off only in the test suite (tests/conftest.py), where a dispatcher
    # started by an app lifespan would pick up leftover rows in the shared
    # test database. Tests drive Dispatcher directly instead.
    run_dispatcher_enabled: bool = True
    # How often the dispatcher looks for queued runs when nothing woke it.
    dispatcher_poll_seconds: float = Field(default=2.0, gt=0)

    # -- App secret ----------------------------------------------------------
    # Signs anonymous trial-identity tokens and salts stored IP hashes.
    #
    # No default, deliberately: a secret with a default is a secret that works
    # silently in dev and is silently worthless in production, where anyone
    # could then mint identities and reset their own trial quota.
    #
    # Rotating it invalidates every trial identity, which resets everyone's
    # allowance. That is acceptable, but worth knowing before rotating.
    # Generate: python -c "import secrets; print(secrets.token_urlsafe(32))"
    app_secret: str

    # -- Hosted trial --------------------------------------------------------
    # Reachable ONLY through Mode.TRIAL in llm/manager.py. Rule 2 of
    # PROVIDER_ARCHITECTURE.md: a BYOK failure never falls back to these.
    #
    # Free -> paid is these values plus the trial limits below. No code change:
    # the adapter is chosen from catalogue.json by provider name.
    hosted_provider: str = "gemini"          # gemini | openrouter | groq
    hosted_model: str = ""                   # blank = the catalogue default
    # SEPARATE key from the development one. Quotas are per-model PER KEY
    # (M0/F6), so a shared key means a demo day exhausts what you build with —
    # and you find out mid-run.
    hosted_api_key: str = ""
    # Optional second hosted model (M-27). A NEW trial run starts on it while
    # the primary's circuit is open; a run never switches model part-way.
    # Still hosted-only: BYOK never falls back (rule 2). Blank = no fallback.
    hosted_fallback_provider: str = ""
    hosted_fallback_model: str = ""
    hosted_fallback_api_key: str = ""
    # Local inference (M-32): an operator-run model server as the hosted
    # model or its fallback, e.g. HOSTED_FALLBACK_PROVIDER=ollama with
    # HOSTED_FALLBACK_BASE_URL=http://ollama:11434/v1. A local entry needs no
    # key. HOSTED_ALLOW_PRIVATE lets these operator-set URLs reach the
    # deployment's own private network (a compose service); link-local and the
    # metadata address stay refused, and BYOK URLs are never affected.
    hosted_base_url: str = ""
    hosted_fallback_base_url: str = ""
    hosted_allow_private: bool = False

    # -- Trial limits (raise these when upgrading to a paid hosted plan) ------
    trial_runs_per_identity: int = Field(default=2, ge=0)
    trial_runs_per_ip: int = Field(default=20, ge=0)
    # Keep BELOW the vendor's own limit, so we hit OUR ceiling first and fail
    # with a message we wrote rather than a 429 mid-run.
    trial_global_daily_runs: int = Field(default=100, ge=0)
    trial_max_steps: int = Field(default=4, ge=1)
    trial_max_tokens: int = Field(default=25_000, ge=1000)
    trial_max_cost_usd: Decimal | None = Field(default=None, gt=0)
    # The hosted model's price, USD per million tokens, copied from the
    # vendor's pricing page for the plan in use. Leave unset on a free tier:
    # cost is then recorded as unknown rather than as a made-up number.
    hosted_price_input_per_mtok: Decimal | None = Field(default=None, ge=0)
    hosted_price_output_per_mtok: Decimal | None = Field(default=None, ge=0)
    # web_search also costs Tavily quota (1,000/month free). knowledge_search
    # and calculator are also the honest demo — they are what makes this
    # visibly different from a chatbot.
    trial_tools: str = "knowledge_search,calculator"

    # -- BYOK ----------------------------------------------------------------
    byok_session_ttl_minutes: int = 120
    byok_allow_custom_base_url: bool = True
    # Ollama needs http://localhost:11434. Safe only when the app runs on the
    # user's own machine — in a hosted deploy there is no user machine, so this
    # MUST stay false in production. See llm/url_guard.py.
    byok_allow_loopback: bool = False

    # -- Client IP behind proxies (see core/client_ip.py) ---------------------
    # How many proxies APPEND to X-Forwarded-For in front of the app. 1 = one
    # edge proxy (Render's). 0 = the app is reached directly and the header is
    # ignored. Too small is safe (users share a proxy's bucket); too large
    # lets clients spoof their IP. Verify at deploy: DEPLOYMENT.md.
    trusted_proxy_hops: int = Field(default=1, ge=0, le=5)

    @property
    def trial_tool_names(self) -> list[str]:
        return [t.strip() for t in self.trial_tools.split(",") if t.strip()]

    # -- Tenancy -------------------------------------------------------------
    # Single-tenant today. tenant_id is carried through every table and query
    # from M4 so multi-tenancy later changes resolve_tenant() and nothing else.
    # Project 1 put its equivalent constant at the endpoint instead, which is
    # why it cannot serve a second institution without touching that endpoint.
    default_tenant_id: int = 1

    # -- Telemetry (M-34) ---------------------------------------------------
    # Prometheus metrics on their OWN port, never the API's: reachable inside
    # the deployment's network, never published with the API. 0 = off.
    # Tracing is on when OTEL_EXPORTER_OTLP_ENDPOINT is set (standard OTel
    # variables; read by campusai_llm.telemetry, not here).
    metrics_port: int = Field(default=0, ge=0, le=65535)

    # Database pool (M-36). Sync endpoints run on a threadpool of 40, and the
    # load test showed what happens when the pool is much smaller: at 100
    # users requests queue for a connection until pool_timeout and fail. Size
    # pool + overflow to the requests (and, in the agent, runs) expected at
    # once, within what the database allows. Defaults are the pre-M-36 values.
    db_pool_size: int = Field(default=5, ge=1, le=100)
    db_max_overflow: int = Field(default=15, ge=0, le=200)

    # -- App -----------------------------------------------------------------
    cors_allowed_origins: str = "*"

    # Vercel gives every preview deployment a unique host
    # (campusagent-a1b2c3-you.vercel.app), so an exact allow-list silently
    # breaks every PR preview — and the failure looks like a 404 on the run,
    # not a CORS error, because the identity cookie is simply never sent.
    #
    # Anchored on purpose: an unanchored pattern would match
    # "evil-campusagent.vercel.app.attacker.com".
    # Example: ^https://campusagent-[a-z0-9-]+\.vercel\.app$
    cors_allowed_origin_regex: str = ""
    log_level: str = "INFO"

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.cors_allowed_origins.split(",") if o.strip()]

    @field_validator("database_url")
    @classmethod
    def _check_driver(cls, v: str) -> str:
        # Catches the most likely copy-paste error from Project 1's config,
        # where the psycopg2 URL is correct. Failing here with a clear message
        # beats a ModuleNotFoundError from deep inside SQLAlchemy's dialect
        # loader, which does not mention the URL at all.
        if v.startswith("postgresql+psycopg2://"):
            raise ValueError(
                "DATABASE_URL uses psycopg2, but this project installs psycopg3. "
                "Change the scheme to postgresql+psycopg://"
            )
        return v

    @model_validator(mode="after")
    def _require_active_provider_keys(self) -> Settings:
        """Require a key for whichever providers are actually in use.

        Checked here rather than per-field because which key is mandatory
        depends on other settings. Making both keys unconditionally required
        would block anyone running with a single provider; making neither
        required would defer the failure to the first LLM call — the exact
        fail-late behaviour this module exists to prevent.
        """
        if not self.require_provider_keys:
            return self
        needed = {self.llm_primary_provider, self.llm_fallback_provider}
        missing = [
            f"{name.upper()}_API_KEY"
            for name in needed
            if not getattr(self, f"{name}_api_key")
        ]
        if missing:
            raise ValueError(
                f"Missing required credential(s): {', '.join(missing)}. "
                f"Active providers: primary={self.llm_primary_provider}, "
                f"fallback={self.llm_fallback_provider}."
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """Cached accessor. Import this, not a module-level instance.

    A module-level `settings = Settings()` (Project 1's approach) evaluates at
    import time, which means tests cannot construct a Settings with different
    values without reaching into the module. lru_cache gives the same
    single-instance behaviour while leaving a seam: tests call
    get_settings.cache_clear().
    """
    return Settings()  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]
