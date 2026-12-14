FROM python:3.13-alpine
RUN adduser -D -u 1001 switcher && mkdir /state && chown switcher /state
# PyJWT and cryptography for GitHub App sign-in. Wheels only, so the build never needs a compiler.
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --only-binary=:all: -r /app/requirements.txt
COPY runner_switch.py /app/runner_switch.py
USER switcher
VOLUME /state
ENTRYPOINT ["python3", "-u", "/app/runner_switch.py"]
