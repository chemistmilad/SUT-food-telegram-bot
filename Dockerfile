FROM docker.arvancloud.ir/python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY config.py timeutil.py cycle.py parser.py state.py dining_auth.py \
     watcher.py notify.py telegram_api.py bot.py foodPlanChecker.py manage.py \
     entrypoint.py ./
COPY panel_project ./panel_project
COPY panel ./panel

EXPOSE 8080
ENTRYPOINT ["python", "entrypoint.py"]
