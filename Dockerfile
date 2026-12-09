# The bridge is one Python file with no packages to install.
FROM python:3.14-alpine AS test
WORKDIR /app
COPY bridge.py test_bridge.py ./
# The image is only built if the tests pass.
RUN python -m unittest -v

FROM python:3.14-alpine
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY --from=test /app/bridge.py ./
# Runs as an unprivileged user, and writes only its heartbeat file under /tmp.
USER 10001:10001
ENTRYPOINT ["python", "/app/bridge.py"]
