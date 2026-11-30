FROM python:3.13-slim
WORKDIR /app
RUN pip install --no-cache-dir certifi
COPY app.py quality.py index.html quality.js ./
ENV OPS_MONITOR_PORT=8095
EXPOSE 8095
CMD ["python", "app.py"]
