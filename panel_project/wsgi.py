import atexit
import os
from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "panel_project.settings")
application = get_wsgi_application()

import bot

bot.startup_bot_runtime()
atexit.register(bot.shutdown_bot_runtime)