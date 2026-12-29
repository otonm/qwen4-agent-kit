# RustingStrata (GPU inference server) from a pinned upstream commit plus patches/ on a Mesa RADV >= 26 runtime.
# Options (.env): STRATA_REF = upstream commit or tag, STRATA_PATCHES = 1 | 0. How to move to a newer version: patches/README.md.
ARG STRATA_REF=6204c2edd0159ebd983fb3fbc692f23f9556945d
ARG STRATA_PATCHES=1

# Why Arch: Mesa 26 has the RDNA4 cooperative-matrix path (up to ~2x prefill vs Mesa 25 on Debian 13).
# Rolling => not reproducible over time; the entrypoint logs `pacman -Q vulkan-radeon` (tested: 26.3.2).
FROM archlinux:latest AS mesa
RUN pacman -Syu --noconfirm --needed vulkan-radeon vulkan-icd-loader vulkan-tools ca-certificates curl \
 && pacman -Scc --noconfirm && rm -rf /var/cache/pacman/pkg/*
ENV AMD_VULKAN_ICD=RADV

FROM rust:1-trixie AS build
ARG STRATA_REF
WORKDIR /src
RUN git init -q && git fetch -q --depth 1 https://github.com/RustingStudio/RustingStrata.git "${STRATA_REF}" && git checkout -q FETCH_HEAD
ARG STRATA_PATCHES
COPY --from=patches *.patch /patches/
RUN if [ "${STRATA_PATCHES}" = 1 ]; then for p in /patches/*.patch; do echo "applying ${p##*/}"; git apply "$p" \
      || { echo "ERROR: ${p##*/} does not fit STRATA_REF=${STRATA_REF}: see patches/README.md, or set STRATA_PATCHES=0"; exit 1; }; done; fi
# x86-64-v3 instead of the repository's target-cpu=native: the image does not depend on the builder CPU.
ENV RUSTFLAGS="-C target-cpu=x86-64-v3" CARGO_PROFILE_RELEASE_DEBUG=0 CARGO_BUILD_JOBS=4
RUN label=$(git rev-parse --short HEAD); [ "${STRATA_PATCHES}" != 1 ] || label="$label, kit patches"; \
    STRATA_BUILD_LABEL="$label" cargo build --release --locked && mkdir /out && cp target/release/rustingstrata LICENSE.md /out/ && cp -r /patches /out/

FROM mesa
ARG STRATA_REF
COPY --from=build /out/rustingstrata /usr/local/bin/rustingstrata
# RustingStrata License 1.0: a copy keeps the license and describes its modifications.
COPY --from=build /out/LICENSE.md /out/patches /usr/share/licenses/rustingstrata/
LABEL org.opencontainers.image.description="Uses RustingStrata by Vasyl Trefilov." strata.ref="${STRATA_REF}"
ENV XDG_CACHE_HOME=/cache STRATA_NO_UPDATE_CHECK=1
EXPOSE 8080
COPY --chmod=755 entrypoint.sh /usr/local/bin/entrypoint.sh
ENTRYPOINT ["entrypoint.sh"]
CMD ["serve"]
