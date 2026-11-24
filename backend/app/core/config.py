from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import List, Optional


class Settings(BaseSettings):
    PROJECT_NAME: str = "SecureFix AI"
    API_V1_STR: str = "/api/v1"
    BACKEND_CORS_ORIGINS: List[str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]

    # Supabase Auth
    SUPABASE_URL: str = ""
    SUPABASE_ANON_KEY: str = ""
    SUPABASE_JWT_SECRET: Optional[str] = None
    SUPABASE_JWT_AUDIENCE: str = "authenticated"
    # Secret key the backend uses to write scans and findings (bypasses RLS).
    # Never expose this to the frontend.
    SUPABASE_SERVICE_ROLE_KEY: str = ""

    # Upload limits
    MAX_UPLOAD_MB: int = 20          # size of the .zip itself
    MAX_EXTRACTED_MB: int = 100      # total size after unzipping (zip bomb guard)
    MAX_FILES: int = 5000            # number of files kept after filtering
    # Where uploads are extracted, one folder per scan. Empty = the system temp folder.
    # Keep it outside the backend folder: `uvicorn --reload` restarts on new files there.
    SCANS_DIR: str = ""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore"
    )

    @property
    def supabase_auth_url(self) -> str:
        return f"{self.SUPABASE_URL.rstrip('/')}/auth/v1"

    @property
    def supabase_rest_url(self) -> str:
        return f"{self.SUPABASE_URL.rstrip('/')}/rest/v1"


settings = Settings()
