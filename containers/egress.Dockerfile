FROM ubuntu:24.04
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends squid ca-certificates libc-bin coreutils bash \
    && rm -rf /var/lib/apt/lists/*
USER 10001:10001
ENTRYPOINT ["/usr/sbin/squid"]