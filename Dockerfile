# syntax=docker/dockerfile:1

# --- build stage: install dependencies into a virtualenv ---
FROM python:3.13-slim AS builder
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
# Dependencies are copied before the code so this layer stays cached
# until requirements.txt changes.
COPY requirements.txt .
# pip removes itself afterwards: the app never installs anything at runtime,
# and the libraries bundled inside pip showed up as HIGH findings in Trivy.
RUN pip install --no-cache-dir -r requirements.txt \
 && pip uninstall --yes pip

# --- runtime stage: only the virtualenv and the app code, no pip cache ---
FROM python:3.13-slim
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION} \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
# The base image ships its own pip; remove it for the same reason as above.
RUN /usr/local/bin/pip uninstall --yes --root-user-action=ignore pip \
 && groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home app
WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY orderflow ./orderflow
# Numeric UID so Kubernetes can verify `runAsNonRoot`.
USER 10001:10001
EXPOSE 8000
# Exec form: Python is PID 1 and receives SIGTERM directly.
# Default is the API; the worker overrides this with `python -m orderflow.worker`.
CMD ["uvicorn", "orderflow.api:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
