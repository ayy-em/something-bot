"""Centralised configuration loaded from environment variables.

The single :class:`Settings` instance is the authoritative source for any
config the app needs. Construction happens at startup via ``get_settings``;
required values that are missing raise :class:`pydantic.ValidationError` so
the service fails fast instead of starting in a half-configured state
(SPEC §9).
"""

import json
from functools import lru_cache
from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from something_really_bot.logging import get_logger

_logger = get_logger(__name__)

# Keys inside the ``telegram-qa-users`` JSON secret whose values are
# *authorized QA Telegram user IDs*. Other keys in that secret (chat/group/
# channel targets used by legacy cron jobs) must NOT be allowlisted.
QA_USER_ID_KEYS: tuple[str, ...] = ("JM_TG_ID", "IRINDICA_CHAT_ID")


class Settings(BaseSettings):
    """Application configuration."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- Core GCP / project ---
    gcp_project_id: str = "something-bot-338300"

    # --- Telegram bot config (single-bot for now; multi-bot in SPEC §16) ---
    telegram_webhook_secret: SecretStr = Field(
        description="Shared secret echoed by Telegram in X-Telegram-Bot-Api-Secret-Token."
    )
    telegram_bot_token: SecretStr = Field(
        description="Telegram bot token used by TelegramClient.send_message."
    )
    telegram_qa_user_ids: Annotated[frozenset[int], NoDecode] = Field(
        default_factory=frozenset,
        validation_alias="TELEGRAM_QA_USERS",
        description=(
            "Authorized QA user IDs, parsed from the telegram-qa-users JSON "
            "secret. Only the JM_TG_ID and IRINDICA_CHAT_ID keys are extracted; "
            "other keys in that secret (group/channel chat IDs) are intentionally "
            "ignored — they are routing targets, not QA users."
        ),
    )
    irindica_chat_id: Annotated[int | None, NoDecode] = Field(
        default=None,
        validation_alias="TELEGRAM_QA_USERS",
        description=(
            "Irindica's private chat_id, extracted from the IRINDICA_CHAT_ID key "
            "of the telegram-qa-users JSON secret. Used by the Friday TikTok "
            "reminder job (#24). ``None`` if the key is absent or malformed."
        ),
    )

    # --- OpenAI (#23) ---
    openai_api_key: SecretStr | None = Field(
        default=None,
        description=(
            "OpenAI API key used by the fallback chat handler (#23). When "
            "unset, OpenAIFallbackHandler replies with a deterministic "
            "apology message instead of calling the API."
        ),
    )
    openai_model: str = Field(
        default="gpt-6-luna",
        description="OpenAI chat model used by the fallback handler.",
    )
    openai_parody_model: str = Field(
        default="gpt-6.1-terra",
        description=(
            "OpenAI chat model used for the voice-memo parody roast (#63). "
            "Kept separate from ``openai_model`` on purpose: the roast wants "
            "a strong model for comic timing, while the shared chat model "
            "also drives the fallback handler and OCR."
        ),
    )
    openai_tts_model: str = Field(
        default="gpt-4o-mini-tts",
        description=(
            "OpenAI text-to-speech model used to vocalize the parody roast "
            "(#63). Current recommended TTS model; ``tts-1`` / ``tts-1-hd`` "
            "are the legacy alternatives."
        ),
    )
    openai_tts_voice: str = Field(
        default="marin",
        description=(
            "Voice for the parody roast (#63). ``gpt-4o-mini-tts`` offers "
            "alloy, ash, ballad, coral, echo, fable, nova, onyx, sage, "
            "shimmer, verse, marin, cedar; marin and cedar are the "
            "highest-quality pair."
        ),
    )
    # --- Parody roast TTS provider ---
    tts_provider: Literal["elevenlabs", "openai"] = Field(
        default="elevenlabs",
        description=(
            "Which text-to-speech provider speaks the parody roast. "
            "``elevenlabs`` falls back to ``openai`` (with a warning) when "
            "ELEVENLABS_API_KEY is unset."
        ),
    )
    elevenlabs_api_key: SecretStr | None = Field(
        default=None,
        description="ElevenLabs API key, from the ELEVENLABS_API_KEY secret.",
    )
    elevenlabs_voice_id: str = Field(
        default="XNrB7jz2HCkpU5yK08kP",
        description="ElevenLabs voice used for the parody roast.",
    )
    elevenlabs_model_id: str = Field(
        default="eleven_multilingual_v2",
        description=(
            "ElevenLabs TTS model. ``eleven_multilingual_v2`` because memos "
            "arrive in several languages and the roast replies in kind."
        ),
    )
    openai_context_bucket: str | None = Field(
        default="something-bot-openai-context",
        description=(
            "GCS bucket holding the persistent .md context files prepended to "
            "every OpenAI chat completion (#26). When unset/empty, no context "
            "is loaded and the fallback handler keeps the #23 no-context "
            "behaviour."
        ),
    )

    # --- Feature flags ---
    hello_world_mode: bool = Field(
        default=False,
        description=(
            "When True, the Hello World/parrot handler from #15 supersedes the "
            "OpenAI fallback for QA private text. Default False — OpenAI wins."
        ),
    )

    # --- BigQuery / GCS (#18, #20) ---
    bigquery_dataset: str = Field(
        default="something_bot",
        description="BigQuery dataset for persistence (RFC #17 / decision 0001).",
    )
    gcs_bucket: str = Field(
        default="something-bot-telegram-files",
        description="GCS bucket for Telegram-uploaded files (RFC #19 / decision 0002).",
    )

    # --- Daily weather QA (#58) ---
    jm_chat_id: Annotated[int | None, NoDecode] = Field(
        default=None,
        validation_alias="TELEGRAM_QA_USERS",
        description=(
            "JM's private chat_id, extracted from the JM_TG_ID key of the "
            "telegram-qa-users JSON secret. Used by the daily-weather-qa job "
            "(#58) to send the daily message as a DM for QA."
        ),
    )

    # --- Cloud Run self-reference ---
    cloud_run_url: str | None = Field(
        default=None,
        description=(
            "Base URL of this Cloud Run service (e.g. https://…run.app). "
            "Set during deploy so the ensure-webhook job can call setWebhook "
            "with the correct URL. When unset, the job no-ops."
        ),
    )

    # --- Cloud Scheduler (#22) ---
    scheduler_service_account_email: str | None = Field(
        default=None,
        description=(
            "OIDC token issuer for incoming /jobs/<name> calls. Required for the "
            "scheduled-jobs endpoint to accept requests; if unset, /jobs/* always 401."
        ),
    )
    scheduler_additional_emails: str | None = Field(
        default=None,
        description=(
            "Comma-separated list of additional service-account emails allowed "
            "to invoke /jobs/* (e.g. the deployer SA for QA workflows). "
            "Checked alongside ``scheduler_service_account_email``."
        ),
    )
    manual_job_token: SecretStr | None = Field(
        default=None,
        description=(
            "Shared secret for hand-invoking a job from a browser via "
            "``GET /jobs/<name>?token=…``. A browser cannot present an OIDC "
            "token, so this is the trust anchor for the GET route. When unset, "
            "GET /jobs/* always 401 — the POST/OIDC route is unaffected."
        ),
    )

    # --- Shared Postgres (#31) ---
    postgres_dsn: SecretStr | None = Field(
        default=None,
        description=(
            "Connection string for the shared Cloud SQL Postgres instance hosting "
            "the something-bot schema (#31). When unset, the Postgres wrapper "
            "is not built and any call site that depends on it gracefully "
            "no-ops. Format: postgres://<user>:<pass>@<host>:5432/<db>?sslmode=require "
            "(or the Cloud SQL Auth Proxy unix socket form: "
            "postgres://<user>:<pass>@/<db>?host=/cloudsql/<project>:<region>:<instance>)."
        ),
    )
    postgres_schema: str = Field(
        default="something_bot",
        description=(
            "Postgres schema the bot writes to inside the shared DB (#31). Created "
            "on first connection if missing (CREATE SCHEMA IF NOT EXISTS)."
        ),
    )
    postgres_instance: SecretStr | None = Field(
        default=None,
        description=(
            "Cloud SQL instance connection name (project:region:instance) for the "
            "shared Postgres instance. When set, the Postgres wrapper routes psycopg "
            "through the Cloud SQL Auth Proxy socket at /cloudsql/<value>/ by "
            "overriding the host kwarg, regardless of what host:port the DSN "
            "specifies. Unset locally so psycopg uses the DSN's host:port verbatim. "
            "Treated as a secret so the value never lands in logs."
        ),
    )

    # --- Daily digest (#25, generalized in #54) ---
    something_group_chat_id: int | None = Field(
        default=None,
        description=(
            "Target Telegram chat for the daily digest (website stats + job "
            "tally — #25, #54). Sourced from the SOMETHING_GROUP_CHAT_ID "
            "secret. When unset, the daily-digest job logs and skips."
        ),
    )

    # --- Google Search Console (#51) ---
    google_oauth_secret_json: SecretStr | None = Field(
        default=None,
        description=(
            "Full Desktop OAuth client JSON downloaded from GCP Console, "
            "sourced from the GOOGLE_OAUTH_SECRET_JSON secret. The bot "
            "parses the ``installed`` block to get the ``client_id`` + "
            "``client_secret`` it needs to refresh the GSC access token. "
            "When unset (or paired ``GSC_OAUTH_REFRESH_TOKEN`` unset), "
            "the digest skips the GSC section per-site instead of failing."
        ),
    )
    google_oauth_client_id: SecretStr | None = Field(
        default=None,
        description=(
            "OAuth Desktop client id (the same value also lives inside "
            "``GOOGLE_OAUTH_SECRET_JSON``). Kept as a standalone secret "
            "for convenience; not read by the runtime."
        ),
    )
    gsc_oauth_refresh_token: SecretStr | None = Field(
        default=None,
        description=(
            "Personal-account OAuth refresh token authorizing the "
            "``webmasters.readonly`` scope (#51). Minted out-of-band via "
            "``scripts/grant_gsc_refresh_token.py`` and stored in the "
            "GSC_OAUTH_REFRESH_TOKEN secret. Paired with "
            "``google_oauth_secret_json`` to refresh GSC access tokens."
        ),
    )

    # --- Optional remote download backend ---
    # Validated as a group by ``features.video_downloader.remote_config``
    # at startup, so a misconfiguration fails with a readable message
    # instead of a pydantic dump of the raw environment.
    downloader_api_url: str | None = Field(
        default=None,
        description=(
            "Base URL of the remote download service. When unset, every "
            "platform uses the built-in yt-dlp downloader."
        ),
    )
    downloader_api_token: SecretStr | None = Field(
        default=None, description="Bearer token for the remote download service."
    )
    downloader_cf_access_client_id: SecretStr | None = Field(
        default=None, description="Optional access client id sent with every API call."
    )
    downloader_cf_access_client_secret: SecretStr | None = Field(
        default=None, description="Optional access client secret sent with every API call."
    )
    downloader_poll_interval_seconds: float = Field(default=2.0, gt=0)
    downloader_max_wait_seconds: float = Field(
        default=180.0, gt=0, description="Budget per job, measured from submission."
    )
    downloader_max_filesize_mb: float = Field(
        default=50.0, gt=0, description="Sent as options.max_filesize_mb."
    )
    admin_notify_chat_id: int | None = Field(
        default=None,
        description="Chat that receives a note for every remote download request.",
    )

    @field_validator(
        "downloader_api_url",
        "downloader_api_token",
        "downloader_cf_access_client_id",
        "downloader_cf_access_client_secret",
        "admin_notify_chat_id",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, raw: Any) -> Any:
        if isinstance(raw, str) and not raw.strip():
            return None
        return raw.strip() if isinstance(raw, str) else raw

    @field_validator("telegram_qa_user_ids", mode="before")
    @classmethod
    def _parse_qa_users(cls, raw: Any) -> Any:
        if not isinstance(raw, str):
            return raw
        payload = _parse_qa_users_payload(raw)
        if payload is None:
            return frozenset()

        ids: set[int] = set()
        for key in QA_USER_ID_KEYS:
            if key not in payload:
                _logger.warning("telegram_qa_users_missing_key", extra={"key": key})
                continue
            try:
                ids.add(int(payload[key]))
            except (TypeError, ValueError):
                _logger.warning("telegram_qa_users_unparseable_value", extra={"key": key})
        return frozenset(ids)

    @field_validator("jm_chat_id", mode="before")
    @classmethod
    def _parse_jm_chat_id(cls, raw: Any) -> Any:
        if not isinstance(raw, str):
            return raw
        payload = _parse_qa_users_payload(raw)
        if payload is None:
            return None
        value = payload.get("JM_TG_ID")
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @field_validator("irindica_chat_id", mode="before")
    @classmethod
    def _parse_irindica_chat_id(cls, raw: Any) -> Any:
        if not isinstance(raw, str):
            return raw
        payload = _parse_qa_users_payload(raw)
        if payload is None:
            return None
        value = payload.get("IRINDICA_CHAT_ID")
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None


def _parse_qa_users_payload(raw: str) -> dict[str, Any] | None:
    """Decode the ``telegram-qa-users`` JSON secret into a dict.

    Returns ``None`` on any structural problem; specific field validators
    log the warning so we don't double-log on every Settings construction.
    """
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        _logger.warning("telegram_qa_users_malformed_json")
        return None
    if not isinstance(payload, dict):
        _logger.warning(
            "telegram_qa_users_not_a_dict", extra={"actual_type": type(payload).__name__}
        )
        return None
    return payload


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached :class:`Settings` instance.

    Cached so dependency injection across many requests doesn't re-parse the
    environment. Tests that need a fresh instance can call
    ``get_settings.cache_clear()``.
    """
    return Settings()
