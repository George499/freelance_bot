import os
from typing import Optional

from dotenv import load_dotenv
from piccolo.conf.apps import AppRegistry
from piccolo.engine.sqlite import SQLiteEngine
from pydantic_settings import BaseSettings

os.environ["PICCOLO_CONF"] = "app.config_reader"

load_dotenv(override=True)


class Settings(BaseSettings):
    piccolo_conf: str = "app.config_reader"

    kw_login: str
    kw_password: str
    kw_phone_last: str
    kw_categories: str

    up_securitytoken: str
    up_useruid: str
    up_orguid: str
    up_question: str
    up_subcategories: str

    tg_token: str
    tg_group: int
    tg_group_link: str
    tg_topic_id: int
    tg_admin: int
    bot_username: str = "your_bot"

    # Webhook-параметры. Если app_base_url пуст — бот идёт в long polling
    # (для VPS без публичного домена / TLS).
    app_base_url: str = ""
    app_host: str = "localhost"
    app_port: int = 8081

    anthropic_api_key: Optional[str] = None

    # Опциональный прокси для Bot API (CF Worker и т.п.)
    # если задан — aiogram пойдёт через него вместо api.telegram.org.
    tg_api_url: Optional[str] = None
    telegram_unix_socket: Optional[str] = None
    telegram_ready: bool = False

    # Опциональный прокси для Anthropic API (CF Worker).
    # Само поле в коде не используется — anthropic SDK читает env-переменную
    # ANTHROPIC_BASE_URL автоматически. Объявлено здесь чтобы pydantic не падал
    # на extra_forbidden когда переменная задана в .env.
    anthropic_base_url: Optional[str] = None
    anthropic_unix_socket: Optional[str] = None

    # v4 раздел 9: первичное значение режима отзыв-фарма при отсутствии
    # farm_mode.json. Поле читается напрямую через os.environ в farm_mode.py;
    # объявлено здесь чтобы pydantic не падал на extra.
    review_farming_mode_default: Optional[str] = None

    # Правка июль 2026 (Группа 3): текущее число отзывов на профиле George.
    # Если заказчик требует «от N отзывов» и N > этого значения — заказ
    # hard-reject (коннект не тратим). Поднимать по мере роста профиля.
    profile_reviews_count: int = 3

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"


db_path = os.path.join("app", "db", "database")
if not os.path.exists(db_path):
    os.makedirs(db_path)

DB = SQLiteEngine("%s/projects.db" % db_path)

APP_REGISTRY = AppRegistry(apps=["app.db.piccolo_app"])
