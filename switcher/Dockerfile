FROM python:3.13-alpine
RUN adduser -D -u 1001 switcher && mkdir /state && chown switcher /state
COPY runner_switch.py /app/runner_switch.py
USER switcher
VOLUME /state
ENTRYPOINT ["python3", "-u", "/app/runner_switch.py"]
