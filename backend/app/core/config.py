from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "Sanjivini"
    environment: str = Field(
        default="development",
        validation_alias=AliasChoices("ENVIRONMENT", "APP_ENV"),
    )
    api_prefix: str = "/api"

    supabase_url: str
    supabase_anon_key: str
    supabase_service_role_key: str

    groq_api_key: str = ""
    groq_text_model: str = "openai/gpt-oss-20b"
    groq_reasoning_model: str = "openai/gpt-oss-120b"
    groq_safety_model: str = "openai/gpt-oss-safeguard-20b"
    groq_vision_model: str = "qwen/qwen3.6-27b"
    groq_stt_model: str = "whisper-large-v3-turbo"

    gemini_api_key: str = ""
    gemini_multimodal_model: str = "gemini-3.5-flash-lite"

    telegram_bot_token: str = ""
    telegram_webhook_secret: str = ""
    telegram_mode: str = "polling"

    # Kapso WhatsApp channel
    kapso_api_key: str = ""
    kapso_phone_number_id: str = ""
    kapso_webhook_secret: str = ""
    kapso_base_url: str = "https://api.kapso.ai/meta/whatsapp"

    jwt_secret: str = "change-me-in-production"
    auth_enabled: bool = True
    dashboard_admin_email: str = "admin@sanjivini.local"
    dashboard_admin_password: str = "change-me-in-production"
    jwt_exp_minutes: int = 720
    cors_origins: str = "http://localhost:5173,http://localhost:3000"
    max_upload_mb: int = 20
    rate_limit_per_minute: int = 60
    nearby_phc_radius_km: float = 25.0
    nearby_facility_radius_km: float = 25.0
    government_facility_radius_km: float = 50.0
    geoapify_timeout_seconds: float = 10.0
    facility_cache_minutes: int = 60
    geoapify_api_key: str = ""
    geoapify_places_limit: int = 40
    asha_telegram_chat_ids: str = ""

    supported_languages: str = "en,te,hi,ta,ml,mr"
    default_language: str = "en"

    supabase_storage_bucket: str = "medical-documents"
    supabase_voice_bucket: str = "voice-messages"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    @model_validator(mode="after")
    def require_authentication_outside_development(self) -> "Settings":
        if not self.auth_enabled and self.environment.strip().lower() not in {
            "development",
            "local",
            "test",
        }:
            raise ValueError("AUTH_ENABLED must be true outside local development")
        return self

    @property
    def cors_list(self) -> list[str]:
        return [x.strip() for x in self.cors_origins.split(",") if x.strip()]

    @property
    def supported_language_codes(self) -> set[str]:
        return {x.strip() for x in self.supported_languages.split(",") if x.strip()}


settings = Settings()
