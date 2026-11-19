FROM python:3.12-slim

RUN useradd --create-home --shell /usr/sbin/nologin --uid 10001 sandbox \
    && mkdir /work \
    && chown sandbox:sandbox /work

COPY access.py /opt/simulator/access.py

USER sandbox
WORKDIR /work
