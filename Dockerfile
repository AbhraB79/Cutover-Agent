FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY alembic.ini .
COPY src ./src
COPY .streamlit ./.streamlit
COPY tests ./tests
RUN useradd -m appuser && mkdir -p /data && chown appuser /data
USER appuser
CMD ["python", "-m", "cutover.agent.main"]
