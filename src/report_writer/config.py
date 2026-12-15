from functools import lru_cache
from typing import Any

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Every setting the app reads, from the environment or .env. .env.example lists them all (a test checks)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    host: str = "127.0.0.1"
    port: int = 8306  # local default, derived from the app's name; the container uses 8000
    log_json: bool = False  # JSON log lines (the deploy sets it)
    database_url: str = "postgresql://report_writer:report_writer@localhost:54631/report_writer"
    # Azure: sign in to PostgreSQL with an Entra token for the managed identity (AZURE_CLIENT_ID) instead of a
    # password; DATABASE_URL then names the identity as its user and holds no password
    database_entra_auth: bool = False

    # Durable Task Scheduler: the local emulator (compose service `dts`), or https://<scheduler>.durabletask.io on
    # Azure, where the managed identity signs in (DefaultAzureCredential)
    dts_endpoint: str = "http://localhost:54632"
    dts_taskhub: str = "report-writer"

    # the model, OpenAI compatible (agentgateway locally, Foundry's /openai/v1/ endpoint on Azure)
    model_base_url: str = "http://localhost:4000/v1"
    model_name: str = "azure-gpt-6-luna"
    model_api_key: SecretStr = SecretStr("not-needed")
    # Azure: an Entra token for the managed identity instead of MODEL_API_KEY (role Cognitive Services OpenAI User)
    model_entra_auth: bool = False
    model_timeout_seconds: float = 120
    # retries of a model call on 429, 5xx, timeouts and connection errors, with backoff (honours Retry-After)
    model_max_retries: int = 10  # without Retry-After the backoff caps at 8 s: 10 retries cover about a minute

    # admission: runs beyond these limits wait in the app's own queue, unsent to the scheduler, until a slot is free.
    # Keep the total below what the model quota carries. A run waiting for an answer takes no slot.
    max_active_runs: int = 6
    max_active_runs_per_user: int = 2
    # watchdog: a round still working after this many minutes is stopped and marked failed. Time spent waiting for
    # the user's answer doesn't count (an answer starts the clock again). 0 switches the watchdog off.
    max_run_minutes: int = 10
    # a step (one model call or one tool call) is tried at most this often, whether it raises or its worker dies;
    # then the run fails. Keeps one bad step from crash-looping every worker.
    max_step_attempts: int = 3
    # a tool call still running after this long is abandoned: the agent hears it timed out and carries on. 0 = off
    tool_timeout_seconds: float = 120
    # durable steps per round before the run fails: a model call takes about 3 (the call, its middleware, its tools).
    # The largest reports so far took about 110. Stops an agent that loops without finishing.
    max_run_steps: int = 300

    worker_name: str = ""  # shown in the run timeline; empty = <hostname>:<pid>
    demo_mode: bool = False  # shows the "kill worker" button: a worker exits in the middle of a run
    stall_after_seconds: int = 600  # an active run without any event for this long is shown as stalled

    # Sign-in with Entra ID: on when ENTRA_CLIENT_ID is set (scripts/entra-setup.sh fills these in .env)
    entra_tenant_id: str = ""
    entra_client_id: str = ""
    entra_client_secret: SecretStr = SecretStr("")
    # Azure: no client secret; the managed identity (AZURE_CLIENT_ID) proves the app's identity to Entra instead,
    # through a federated credential on the app registration (scripts/azure-entra.sh)
    entra_managed_identity: bool = False
    session_secret: SecretStr = SecretStr("")  # encrypts the session cookie; changing it signs everyone out
    session_hours: int = 8  # absolute session lifetime: then Entra is asked again (silently while signed in there)
    admin_role: str = "Reports.Admin"  # the app role that sees every run and edits definitions
    public_url: str = ""  # https://... behind a TLS-terminating proxy, where the app sees http; empty locally

    @property
    def auth_enabled(self) -> bool:
        return bool(self.entra_client_id)

    @model_validator(mode="after")
    def _auth_complete(self) -> Settings:
        if self.auth_enabled:
            missing = [
                name
                for name, value in [
                    ("ENTRA_TENANT_ID", self.entra_tenant_id),
                    ("ENTRA_CLIENT_SECRET", self.entra_client_secret.get_secret_value() or self.entra_managed_identity),
                    ("SESSION_SECRET", self.session_secret.get_secret_value()),
                ]
                if not value
            ]
            if missing:
                raise ValueError(f"ENTRA_CLIENT_ID is set, so sign-in is on, but {', '.join(missing)} is missing")
        return self

    @property
    def db_url(self) -> str:
        """DATABASE_URL with the psycopg 3 driver, whatever scheme it was given in (Azure hands out postgresql://)."""
        scheme, _, rest = self.database_url.partition("://")
        return f"postgresql+psycopg://{rest}" if scheme in ("postgres", "postgresql") else self.database_url


@lru_cache
def get_settings() -> Settings:
    return Settings()


def settings_without_env_file(**values: Any) -> Settings:
    """Settings from these values and the environment only: .env is not read (tests, tools)."""
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]  (pydantic-settings' init option)
