# The dashboard image's base images. This file is never built: it is the one place Dependabot's docker
# ecosystem reads, and tests/test_base_image_pins.py fails until DEFAULT_*_IMAGE in
# backend/generator/dashboard_deployment.py carries the same digests.
FROM node:22-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS node
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS python
