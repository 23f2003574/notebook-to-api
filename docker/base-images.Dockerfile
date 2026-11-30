# The dashboard image's base images. This file is never built: it is the one place Dependabot's docker
# ecosystem reads, and tests/test_base_image_pins.py fails until DEFAULT_*_IMAGE in
# backend/generator/dashboard_deployment.py carries the same digests.
FROM node:22-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS node
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS python
# Generated notebook applications are built FROM the entry whose tag matches the Python that compiled them
# (backend/generator/docker_generator.py: tracked_python_image); Dependabot keeps every line current.
FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34 AS python311
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS python312
