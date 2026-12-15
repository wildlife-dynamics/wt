ARG PIXI_BASE_IMAGE=ghcr.io/prefix-dev/pixi:0.78.0
FROM ${PIXI_BASE_IMAGE}

ARG WT_INVOKERS_VERSION
ENV PATH="/root/.pixi/bin:${PATH}"

# Only obstore is added, not wt-invokers-gcp: the proxy needs it to write a failure
# result.json to an object-store results URL, and this image runs untrusted workflow
# code, so it skips the Cloud Batch/Run SDKs it doesn't use. `--with` adds it to the
# environment without exposing binaries of its own.
# Version range: keep in sync with wt-invokers/pyproject.toml.
RUN pixi global install \
    -c https://prefix.dev/ecoscope-workflows \
    -c conda-forge \
    wt-invokers==${WT_INVOKERS_VERSION} \
    --with "obstore>=0.6.0,<1.0.0"
RUN mkdir -p /work /results

ENTRYPOINT ["wt-invokers.sandbox"]
