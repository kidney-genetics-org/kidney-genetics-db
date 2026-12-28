FROM postgres:17.12-alpine3.24@sha256:f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73 AS production

# Pick up Alpine security fixes newer than the base image; stage name matches trivy-security-scan.yml no-cache-filters.
RUN apk upgrade --no-cache
