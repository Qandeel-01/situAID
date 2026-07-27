FROM postgis/postgis:16-3.4

# Install pgvector from the PostgreSQL apt repository
# (the postgis image already has the PG apt repo configured)
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-16-pgvector \
    && rm -rf /var/lib/apt/lists/*
