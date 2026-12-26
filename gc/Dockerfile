FROM rust:1.90.0-bookworm@sha256:3914072ca0c3b8aad871db9169a651ccfce30cf58303e5d6f2db16d1d8a7e58f AS build
WORKDIR /src
COPY . .
RUN cargo build --release --locked

FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c
COPY --from=build /src/target/release/arena-gc /usr/local/bin/arena-gc
COPY LICENSE THIRD_PARTY_NOTICES.txt /usr/share/doc/arena-gc/
USER 65532:65532
ENTRYPOINT ["/usr/local/bin/arena-gc"]
