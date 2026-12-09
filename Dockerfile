# The wallet mock as a container image.
#   docker build -t igaming-wallet-mock .
#   docker run --rm -p 8080:8080 igaming-wallet-mock

# A small official image with Python; the wallet needs nothing else
FROM python:3.13-slim

WORKDIR /app

# Only the server goes into the image (see .dockerignore for what stays out)
COPY wallet_mock.py .

# Inside a container: listen on all interfaces, write JSON logs for log tools.
# Each can be changed at start: docker run -e LOG_FORMAT=text ...
ENV WALLET_HOST=0.0.0.0 \
    WALLET_PORT=8080 \
    LOG_FORMAT=json \
    PYTHONUNBUFFERED=1

# Don't run as root inside the container
RUN useradd --no-create-home wallet
USER wallet

EXPOSE 8080

# Docker marks the container "healthy" once /health answers (the image has no curl, so Python asks)
HEALTHCHECK --interval=10s --timeout=3s --start-period=3s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/health', timeout=2)"

# docker stop sends this signal: the server handles Ctrl+C (SIGINT) and stops at once
STOPSIGNAL SIGINT

CMD ["python", "wallet_mock.py"]
