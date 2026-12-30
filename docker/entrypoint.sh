#!/bin/sh
# Runs before the container's main command: wait for the database, apply
# migrations, collect static files, then hand off to gunicorn (or whatever
# command was passed, e.g. `docker compose run web python manage.py shell`).
set -e

if [ "${DB_ENGINE:-sqlite}" = "mysql" ]; then
  echo "Waiting for database at ${DB_HOST}:${DB_PORT:-3306}..."
  python - <<'EOF'
import os, sys, time
import pymysql
for attempt in range(60):
    try:
        pymysql.connect(
            host=os.environ["DB_HOST"], port=int(os.environ.get("DB_PORT", "3306")),
            user=os.environ.get("DB_USER", "root"), password=os.environ.get("DB_PASSWORD", ""),
            database=os.environ.get("DB_NAME"),
        ).close()
        sys.exit(0)
    except Exception as exc:
        last = exc
        time.sleep(2)
print(f"Database not reachable: {last}", file=sys.stderr)
sys.exit(1)
EOF
fi

if [ "${RUN_MIGRATIONS:-1}" = "1" ]; then
  python manage.py migrate --noinput
fi
python manage.py collectstatic --noinput

exec "$@"
