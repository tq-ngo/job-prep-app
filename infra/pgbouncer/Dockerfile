# syntax=docker/dockerfile:1
FROM alpine:3.21

RUN apk upgrade --no-cache \
 && apk add --no-cache pgbouncer \
 && addgroup -S -g 1001 pgbouncer \
 && adduser -S -u 1001 -G pgbouncer pgbouncer

COPY entrypoint.sh /usr/local/bin/pgbouncer-entrypoint.sh
RUN chmod 755 /usr/local/bin/pgbouncer-entrypoint.sh

USER pgbouncer
EXPOSE 6432

HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=5 \
    CMD ["nc", "-z", "127.0.0.1", "6432"]

ENTRYPOINT ["/usr/local/bin/pgbouncer-entrypoint.sh"]
