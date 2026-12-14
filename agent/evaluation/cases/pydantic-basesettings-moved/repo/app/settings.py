from pydantic import BaseSettings


class Settings(BaseSettings):
    database_url: str = "sqlite:///local.db"
    debug: bool = False

    class Config:
        env_prefix = "APP_"
