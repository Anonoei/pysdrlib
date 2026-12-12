# syntax=docker/dockerfile:1
# A pysdrlib server in a container (docs/guide/docker.md)
#
#   docker build -t pysdrlib .                          the released wheel from PyPI (nothing is compiled): the default
#   docker build --target source -t pysdrlib:dev .      this checkout, built as the release wheels are
#   docker build --target source --build-arg DRIVERS="hackrf extio" -t pysdrlib:dev .      only these radios' libraries
#
#   docker compose up -d                                the server (compose.yaml)
#   docker run --rm pysdrlib info                       any other pysdrlib command
ARG PYTHON_VERSION=3.13
ARG DEBIAN=trixie
# The release installed (--build-arg). 0.10.0 on: before it, a server let clients transmit without --allow-tx
ARG PYSDRLIB_VERSION=0.10.0

# ---- what every image shares
FROM python:${PYTHON_VERSION}-slim-${DEBIAN} AS runtime
# (a home any --user can write: caches, and the images a USRP or bladeRF downloads)
RUN useradd --uid 1000 --create-home pysdrlib \
    && install -d -o pysdrlib -g pysdrlib /data /home/pysdrlib/.cache \
    && chmod 1777 /home/pysdrlib /home/pysdrlib/.cache
ENV HOME=/home/pysdrlib PYTHONUNBUFFERED=1
WORKDIR /data
# Eight radios, three ports each
EXPOSE 5555 5565-5588
# (the server stops cleanly on SIGINT; the first process of a container ignores SIGTERM)
STOPSIGNAL SIGINT
ENTRYPOINT ["pysdrlib"]
CMD ["server", "--bind", "tcp://0.0.0.0:5555", "--port-range", "5565-5588", "--max-devices", "8"]

# ---- the checkout's wheel: the radios' libraries from the vendored sources (tools/bundle.py), then the extensions
FROM python:${PYTHON_VERSION}-slim-${DEBIAN} AS build
RUN apt-get update && apt-get install -y --no-install-recommends build-essential cmake pkg-config patch \
    && rm -rf /var/lib/apt/lists/*
# Which radios' libraries (empty: all of them)
ARG DRIVERS=""
WORKDIR /src
COPY . .
# (the work folder is kept between builds: a library is built again only when what goes into it changed)
RUN --mount=type=cache,target=/work PYSDRLIB_BUNDLE_REUSE=1 python tools/bundle.py --work /work ${DRIVERS}
RUN pip wheel --no-cache-dir --no-deps -w /wheels .

# ---- this checkout (--target source)
FROM runtime AS source
ARG DRIVERS=""
RUN --mount=type=bind,from=build,source=/wheels,target=/wheels \
    pip install --no-cache-dir "$(echo /wheels/*.whl)[remote]"
# (every radio's library loads, when all were asked for)
RUN --mount=type=bind,from=build,source=/src/tools,target=/tools \
    python -c "from pysdrlib.base.lib import _samples" && if [ -z "$DRIVERS" ]; then python /tools/check_bundled.py; fi
USER pysdrlib

# ---- the release. Last, so that it is what `docker build .` gives
FROM runtime AS release
ARG PYSDRLIB_VERSION
# (--only-binary: no wheel is an error, not a build)
RUN pip install --no-cache-dir --only-binary=pysdrlib "pysdrlib[remote]==${PYSDRLIB_VERSION}" \
    && python -c "from pysdrlib.base.lib import _samples"
USER pysdrlib
