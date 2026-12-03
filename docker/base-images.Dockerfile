# The dashboard image's base images. This file is never built: it is the one place Dependabot's docker
# ecosystem reads, and tests/test_base_image_pins.py fails until DEFAULT_*_IMAGE in
# backend/generator/dashboard_deployment.py carries the same digests.
FROM node:22-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS node
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS python
# Generated notebook applications are built FROM the entry whose tag matches the Python that compiled them
# (backend/generator/docker_generator.py: tracked_python_image); Dependabot keeps every line current.
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS python311
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS python312
