FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libffi-dev && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/

RUN mkdir -p /app/data

ENV PYTHONPATH=/app/src
ENV AGENT_DB_PATH=/app/data/agent.db
ENV APP_ENV=production

EXPOSE 8000

CMD ["uvicorn", "agent_app.web_app:app", "--host", "0.0.0.0", "--port", "8000", "--app-dir", "src"]
