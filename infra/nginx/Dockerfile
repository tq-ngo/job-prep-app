# syntax=docker/dockerfile:1
FROM nginx:alpine

# Apply Alpine security updates so container scans stay green.
RUN apk upgrade --no-cache

ENV NGINX_ENVSUBST_FILTER=^SERVER_NAME$

COPY nginx.conf /etc/nginx/nginx.conf
COPY templates /etc/nginx/templates
COPY snippets /etc/nginx/snippets
COPY tls.conf.template /etc/nginx/tls.conf.template
COPY docker-entrypoint.d/25-tls-and-realip.sh /docker-entrypoint.d/25-tls-and-realip.sh

RUN chmod +x /docker-entrypoint.d/25-tls-and-realip.sh
