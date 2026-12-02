FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY config.py timeutil.py cycle.py parser.py state.py dining_auth.py \
     watcher.py notify.py telegram_api.py bot.py foodPlanChecker.py ./

# Deliberately no fixed uid/gid. The container starts as root, and the app
# takes ownership of the bind-mounted /data volume and then drops privileges to
# the volume's owner (or APP_UID/APP_GID, default 1000). That way the same
# image works on any host without matching a uid.
#
# Default command runs the Telegram webhook bot. The compose file also runs
# this image as `python foodPlanChecker.py` for the standalone checker.
#
# The webhook server binds to 127.0.0.1:8080 by default; the ngrok container
# (host networking) forwards the public HTTPS domain to it.
EXPOSE 8080
CMD ["python", "bot.py"]
