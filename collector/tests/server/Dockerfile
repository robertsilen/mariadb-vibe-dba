# A MariaDB server to run the collector on: the official image, the tools the collector
# calls, and MariaDB Shell. run.py builds it for each version and copies the plugin in.

# Above the first FROM, or the one that uses it does not see it.
ARG MARIADB_VERSION=12.3

# The shell is a large download: once for all versions.
FROM mariadb:12.3 AS shell
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates
ARG MARIADB_SHELL_TAG=v26.12.0
RUN curl -fsSL https://github.com/mariadb-corporation/mariadb-shell/raw/main/install.sh \
    | MARIADB_SHELL_TAG=${MARIADB_SHELL_TAG} MARIADB_SHELL_PREFIX=/opt/mariadb-shell \
      MARIADB_SHELL_BINDIR=/opt/mariadb-shell/bin sh

FROM mariadb:${MARIADB_VERSION}
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      procps sysstat iproute2 lsof tzdata \
 && rm -rf /var/lib/apt/lists/*
COPY --from=shell /opt/mariadb-shell /opt/mariadb-shell
RUN ln -s /opt/mariadb-shell/bin/mariadb-shell /usr/local/bin/ && mariadb-shell --version
COPY server.cnf /etc/mysql/conf.d/server.cnf
COPY schema.sql load.sh /test/
RUN mkdir -p /var/log/mysql && chown mysql:mysql /var/log/mysql \
 && chmod 0644 /etc/mysql/conf.d/server.cnf && chmod 0755 /test/load.sh
