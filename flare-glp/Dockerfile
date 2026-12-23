# syntax=docker/dockerfile:1
# ===========================================================================
# Unified Flare + GLP steering proxy image for all littlecedar flare-glp arms.
#
# Both serving binaries compile in one Rust 1.94.1 stage:
#   - /usr/local/bin/flare            Stock Hyperflare serving runtime built
#                                     from FLARE_REPO@FLARE_REF (v0.7.10 plus
#                                     preparation-only fork patches)
#   - /usr/local/bin/flare-glp-proxy  Fail-closed HTTP/SSE/WebSocket model-alias
#                                     proxy injecting Helios core_parameters
#
# Build and push from the repository root with flare-glp/build.sh; pin.json is
# the single runtime pin. The serving recipes all reference the one image
# digest recorded in pin.json.
#
# Not in this image: any model core, source checkpoint, or GLP GGUF file. The
# serving recipe resolves the core from the configured HF cache snapshot
# (Sparkrun mounts it at /cache/huggingface), materializes a hardlinked real-
# directory core tree there, and serves its model.safetensors directly
# (production trust under /cache/runtime/flare/trust); the GLP vector is staged
# under /cache/runtime/glp/.
# See mods/flare-glp-launcher/README.md for Ignition export and join
# commands.
# ===========================================================================

FROM rust:1.94.1-slim-trixie@sha256:cf09adf8c3ebaba10779e5c23ff7fe4df4cccdab8a91f199b0c142c53fef3e1a AS build

ARG FLARE_REPO=https://github.com/littlecedar/hyperflare-inference
ARG FLARE_REF=1e4df71777b32b3d0befffe6f7f715f4ad0d95e6
ARG PROXY_REVISION=sha256:513530c666c54afa27336d060e3b0d317ca6df39717bad86f823b78d63996cc6
ARG TARGETARCH

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential ca-certificates cmake git nasm pkg-config protobuf-compiler \
    && if [ "$(dpkg --print-architecture)" = arm64 ]; then \
        apt-get install -y --no-install-recommends libibverbs-dev; \
    fi \
    && rm -rf /var/lib/apt/lists/*

# Assert an exact 40-hex FLARE_REF; branch refs are resolved by fetch.
RUN git init /src/hyperflare-inference \
    && git -C /src/hyperflare-inference remote add origin "${FLARE_REPO}" \
    && git -C /src/hyperflare-inference fetch --depth 1 origin "${FLARE_REF}" \
    && git -C /src/hyperflare-inference checkout --detach FETCH_HEAD \
    && if printf '%s' "${FLARE_REF}" | grep -Eq '^[0-9a-f]{40}$'; then \
           test "$(git -C /src/hyperflare-inference rev-parse HEAD)" = "${FLARE_REF}"; \
       fi

COPY flare-glp-proxy/ /src/flare-glp-proxy/

# Build both Rust binaries in the same stage sharing the Cargo registry cache.
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,id=flare-target-${TARGETARCH},target=/src/hyperflare-inference/flare-cli/target \
    --mount=type=cache,id=flare-glp-proxy-target-${TARGETARCH},target=/src/flare-glp-proxy/target \
    cargo build --locked --release \
        --manifest-path /src/hyperflare-inference/flare-cli/Cargo.toml \
        --bin flare \
    && install -Dm755 /src/hyperflare-inference/flare-cli/target/release/flare /out/flare \
    && strip /out/flare \
    && cargo test --locked --release \
        --manifest-path /src/flare-glp-proxy/Cargo.toml \
    && cargo build --locked --release \
        --manifest-path /src/flare-glp-proxy/Cargo.toml \
        --bin flare-glp-proxy \
    && install -Dm755 /src/flare-glp-proxy/target/release/flare-glp-proxy /out/flare-glp-proxy \
    && strip /out/flare-glp-proxy

# Build gates: verify the rank-local startup path, every flag the flare-glp
# plugin renders on v0.7.10 (including origin checks, interactive scheduling,
# greedy memory limits, pool budgets, and hidden rendezvous options), reject
# retired keys, and assert the proxy's full CLI surface.
RUN /out/flare run --prestaged --help >/dev/null \
    && /out/flare run --deployment gb10-tp1 --help >/dev/null \
    && /out/flare run --tensor-parallel 1 --help >/dev/null \
    && /out/flare run --allow-origin http://localhost:3000 --help >/dev/null \
    && /out/flare run --scheduler-policy interactive --help >/dev/null \
    && /out/flare run --memory-limit greedy --help >/dev/null \
    && /out/flare run --pool-vram=1G --help >/dev/null \
    && /out/flare run --pool-ram=1G --help >/dev/null \
    && /out/flare run --rendezvous-token-file /tmp/rendezvous-token --help >/dev/null \
    && /out/flare run --expected-envelope 00 --help >/dev/null \
    && ! /out/flare run --flare-build-gate-unknown-flag --help >/dev/null 2>&1 \
    && ! /out/flare run --scheduler-terminal-value 1 --help >/dev/null 2>&1 \
    && ! /out/flare run --scheduler-terminal-age-price 1 --help >/dev/null 2>&1 \
    && ! /out/flare run --scheduler-checkpoint-extra-work-fraction 0.5 --help >/dev/null 2>&1 \
    && ! /out/flare run --mtp-verification-token-budget 1 --help >/dev/null 2>&1 \
    && ! /out/flare run --mtp-max-verification-token-budget 1 --help >/dev/null 2>&1 \
    && ! /out/flare run --mtp-adaptive-verification-alpha 0.5 --help >/dev/null 2>&1 \
    && ! /out/flare run --pool-vram-memory 1G --help >/dev/null 2>&1 \
    && ! /out/flare run --pool-ram-memory 1G --help >/dev/null 2>&1 \
    && /out/flare-glp-proxy --help | grep -F -- '--steered-alpha' \
    && /out/flare-glp-proxy --help | grep -F -- '--no-request-log' \
    && /out/flare-glp-proxy --help | grep -F -- '--trusted-proxies' \
    && /out/flare-glp-proxy --help | grep -F -- '--no-log-path'

FROM debian:trixie-slim@sha256:62bd423aeee912639ca8ee681c2b762cb3e25137e0a92b20be455898a9f034ad

ARG FLARE_REF=1e4df71777b32b3d0befffe6f7f715f4ad0d95e6
ARG PROXY_REVISION=sha256:513530c666c54afa27336d060e3b0d317ca6df39717bad86f823b78d63996cc6

LABEL org.opencontainers.image.source="https://github.com/littlecedar/sparkrun-recipe-registry" \
      org.opencontainers.image.description="Stock Hyperflare serving runtime (${FLARE_REF}) plus Rust flare-glp-proxy for littlecedar GLP steering arms on DGX Spark" \
      org.opencontainers.image.licenses="Apache-2.0 AND AGPL-3.0-or-later" \
      org.opencontainers.image.revision="${FLARE_REF}" \
      org.littlecedar.flare.ref="${FLARE_REF}" \
      org.littlecedar.flare.proxy.revision="${PROXY_REVISION}"

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libgcc-s1 \
    && if [ "$(dpkg --print-architecture)" = arm64 ]; then \
        apt-get install -y --no-install-recommends \
            libibverbs1 ibverbs-providers ibverbs-utils; \
    fi \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 flare \
    && useradd --uid 10001 --gid flare --create-home --no-log-init \
        --shell /usr/sbin/nologin flare

COPY --from=build /out/flare /usr/local/bin/flare
COPY --from=build /out/flare-glp-proxy /usr/local/bin/flare-glp-proxy
COPY --from=build /src/hyperflare-inference/LICENSE /usr/share/doc/flare/
COPY --from=build /src/hyperflare-inference/NOTICE /usr/share/doc/flare/
COPY --from=build /src/hyperflare-inference/THIRD_PARTY_NOTICES.md /usr/share/doc/flare/
COPY --from=build /src/hyperflare-inference/helios/licenses/ /usr/share/doc/flare/licenses/
COPY --from=build /src/hyperflare-inference/third_party/rust/ /usr/share/doc/flare/third_party/rust/

# Link gate and RDMA user-space gate (arm64): both binaries must resolve every
# shared library and libibverbs must find its mlx5 provider inside this image.
RUN set -eux; \
    for b in /usr/local/bin/flare /usr/local/bin/flare-glp-proxy; do \
        test -x "$b"; \
        ! ldd "$b" | grep -q "not found"; \
    done; \
    if [ "$(dpkg --print-architecture)" = arm64 ]; then \
        out=$(ibv_devinfo -l 2>&1 || true); printf '%s\n' "$out"; \
        ! printf '%s\n' "$out" | grep -q "couldn't open config directory"; \
        test -e /etc/libibverbs.d/mlx5.driver; \
    fi

EXPOSE 8000
STOPSIGNAL SIGTERM
ENTRYPOINT []
CMD ["/usr/local/bin/flare", "--help"]
