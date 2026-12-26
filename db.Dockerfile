FROM postgis/postgis:16-3.4

# Install pgvector from the PostgreSQL apt repository.
# The base image is Debian bullseye, which apt.postgresql.org no longer serves;
# its packages moved to apt-archive.postgresql.org, so point apt there first.
RUN sed -i 's#http://apt.postgresql.org/pub/repos/apt#https://apt-archive.postgresql.org/pub/repos/apt#' \
        /etc/apt/sources.list.d/pgdg.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends postgresql-16-pgvector \
    && rm -rf /var/lib/apt/lists/*
