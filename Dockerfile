# syntax=docker/dockerfile:1
FROM python:3.12-slim AS base
# Long timeout + retries: slow/flaky links to PyPI otherwise fail with ReadTimeoutError.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PIP_DEFAULT_TIMEOUT=120 PIP_RETRIES=10 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
RUN useradd --create-home --uid 10001 app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
# BuildKit cache mount: downloaded wheels survive failed/repeated builds without bloating the image.
RUN --mount=type=cache,target=/root/.cache/pip pip install ".[postgres]"
COPY config ./config
COPY fixtures ./fixtures
# Postman collections + environment for the browser API tester at "/"
# (turn it off in production: SWIFT_SCREENING_API_TESTER=false).
COPY postman ./postman
RUN mkdir -p /app/data && chown -R app /app/data
USER app
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz').status==200 else 1)"
CMD ["swift-screening", "serve", "--host", "0.0.0.0", "--port", "8080"]
