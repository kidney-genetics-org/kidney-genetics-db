FROM postgres:17.12-alpine3.24@sha256:f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73

# The upstream image predates Alpine's CVE-2026-85091 (zlib) and CVE-2026-107891 (musl) fixes.
# Minimum versions: Alpine keeps only the newest build, so exact pins break later rebuilds.
RUN apk add --upgrade --no-cache 'zlib>=1.3.2-r1' 'musl>=1.2.6-r3' 'musl-utils>=1.2.6-r3'
