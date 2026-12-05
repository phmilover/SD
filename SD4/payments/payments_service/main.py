import logging
from functools import partial

from .app import create_app
from .rabbit import RabbitPublisher, consume_forever
from .settings import Settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

settings = Settings.from_env()
app = create_app(
    settings,
    RabbitPublisher(settings.rabbitmq_url),
    consume=partial(consume_forever, settings.rabbitmq_url),
)
