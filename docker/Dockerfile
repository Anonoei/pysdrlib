# syntax=docker/dockerfile:1
# A pysdrlib server in a container, from the released wheel on PyPI: nothing is compiled (docs/guide/docker.md)
#
#   cd docker && docker compose up -d                   the server (compose.yaml)
#   docker build -t pysdrlib docker                     only the image
#   docker run --rm pysdrlib info                       any other pysdrlib command
#
# This checkout in place of the release: Dockerfile.source
FROM python:3.13-slim-trixie
# (a home any --user can write: caches, and the images a USRP or bladeRF downloads)
RUN useradd --uid 1000 --create-home pysdrlib \
    && install -d -o pysdrlib -g pysdrlib /data /home/pysdrlib/.cache \
    && chmod 1777 /home/pysdrlib /home/pysdrlib/.cache
ENV HOME=/home/pysdrlib PYTHONUNBUFFERED=1
WORKDIR /data
# The release installed (the release workflow passes the tag's version). 0.10.0 on: before it, a server let clients
# transmit without --allow-tx (--only-binary: no wheel is an error, not a build)
ARG PYSDRLIB_VERSION=0.10.0
RUN pip install --no-cache-dir --only-binary=pysdrlib "pysdrlib[remote]==$PYSDRLIB_VERSION" \
    && python -c "from pysdrlib.base.lib import _samples"
USER pysdrlib
# Eight radios, three ports each
EXPOSE 5555 5565-5588
# (the server stops cleanly on SIGINT; the first process of a container ignores SIGTERM)
STOPSIGNAL SIGINT
ENTRYPOINT ["pysdrlib"]
CMD ["server", "--bind", "tcp://0.0.0.0:5555", "--port-range", "5565-5588", "--max-devices", "8"]
