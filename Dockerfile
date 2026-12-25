FROM python:3.13.5-slim-bookworm
WORKDIR /app
RUN pip install --no-cache-dir --disable-pip-version-check certifi==2024.8.30 \
    && addgroup --system --gid 10001 monitor \
    && adduser --system --uid 10001 --gid 10001 --home /app --no-create-home monitor \
    && mkdir -p /app/data \
    && chown -R 10001:10001 /app
COPY app.py quality.py quality_review.py quality_sampler.py account_monitor.py account_tuning.py account_policy.py index.html quality.js accounts.html accounts.js monitor-shell.css monitor-shell.js ./
COPY usage.py usage.html usage.js schedule.js manage.html manage.js ./
ENV OPS_MONITOR_PORT=8095
# Named operators and tuning scope stay in the deployment environment.
ENV OPS_ACCOUNT_TUNING_ENABLED=true
ENV OPS_ACCOUNT_SCHEDULING_ENABLED=true
ENV OPS_ACCOUNT_RESET_CARDS_ENABLED=true
EXPOSE 8095
USER 10001:10001
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8095/health', timeout=4)"
CMD ["python", "app.py"]
