# The API and the card worker (one image; docker-compose.yml starts each with its own command).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
# Collect the admin's static files at build time; WhiteNoise serves them from STATIC_ROOT.
# The settings need these variables to load; nothing here connects to a database.
RUN SECRET_KEY=build-only DB_NAME=unused DB_USER=unused DB_PASSWORD=unused \
    python manage.py collectstatic --noinput
ENV WHITENOISE_USE_FINDERS=False

# Run as an ordinary user, not root.
RUN useradd --create-home --uid 10001 app
USER app

EXPOSE 8000
CMD ["gunicorn", "kenyastrivia.wsgi:application", "--config", "gunicorn.conf.py"]
