FROM python:3.12-slim

RUN apt-get update \
    && apt-get install --no-install-recommends -y ca-certificates docker-cli git \
    && docker --version \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/aep
COPY pyproject.toml ./
COPY src/ src/
COPY schemas/ schemas/
RUN python -m pip install --no-cache-dir .
RUN python -c "import sqlite3; db = sqlite3.connect(':memory:'); db.execute('CREATE TABLE probe(value INTEGER)'); db.close()"

ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/aep/src
CMD ["python", "-m", "aep.local_service", "serve"]
