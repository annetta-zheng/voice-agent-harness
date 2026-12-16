# One image for every process: the engine, the workers, the exporter, the mock system of record,
# the owner-side setup and the tests. The command picks the process.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY harness ./harness
COPY mock ./mock
COPY chaos ./chaos
COPY evals ./evals
COPY db ./db
COPY schema ./schema
COPY examples ./examples
COPY scripts ./scripts
COPY tests ./tests
COPY pyproject.toml .

RUN useradd --system --uid 10001 harness && mkdir /state && chown harness /state
USER harness

EXPOSE 8080
CMD ["uvicorn", "harness.app:app", "--host", "0.0.0.0", "--port", "8080"]
