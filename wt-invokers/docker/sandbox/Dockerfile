ARG PIXI_BASE_IMAGE=ghcr.io/prefix-dev/pixi:0.78.0
FROM ${PIXI_BASE_IMAGE}

ARG WT_INVOKERS_VERSION
ENV PATH="/root/.pixi/bin:${PATH}"

# obstore lives in wt-invokers' `gcp` extra, which conda cannot express; `--with`
# adds it to the environment without exposing binaries of its own. Without it the
# proxy cannot write a failure result.json to an object-store results URL.
# Version range: keep in sync with wt-invokers/pyproject.toml.
RUN pixi global install \
    -c https://prefix.dev/ecoscope-workflows \
    -c conda-forge \
    wt-invokers==${WT_INVOKERS_VERSION} \
    --with "obstore>=0.6.0,<1.0.0"
RUN mkdir -p /work /results

ENTRYPOINT ["wt-invokers.sandbox"]
