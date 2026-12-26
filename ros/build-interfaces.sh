#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 1 || -z "$1" ]]; then
    printf 'Usage: %s <output-directory>\n' "$0" >&2
    exit 2
fi

here=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$1/install"
output=$(cd "$1" && pwd)
distro=${EFC_ROS_DISTRO:-kilted}
case "$distro" in
    foxy|humble|jazzy|kilted) ;;
    *)
        printf 'Unsupported EFC_ROS_DISTRO: %s (expected foxy, humble, jazzy, or kilted)\n' "$distro" >&2
        exit 2
        ;;
esac
image=${EFC_ROS_BUILD_IMAGE:-ros:${distro}-ros-base}

docker run --rm --pull=missing --network none --entrypoint bash \
    --user "$(id -u):$(id -g)" --env HOME=/tmp --env "EFC_ROS_DISTRO=$distro" \
    --mount "type=bind,source=$here/efc_interfaces,target=/src/efc_interfaces,readonly" \
    --mount "type=bind,source=$here/efc_arena_driver,target=/src/efc_arena_driver,readonly" \
    --mount "type=bind,source=$output,target=/work" \
    --mount "type=bind,source=$output/install,target=/opt/efc/interfaces" \
    --workdir /work "$image" -ec '
        source "/opt/ros/$EFC_ROS_DISTRO/setup.bash"
        colcon --log-base /work/log build \
            --base-paths /src \
            --packages-select efc_interfaces efc_arena_driver \
            --build-base /work/build \
            --install-base /opt/efc/interfaces \
            --merge-install
    '
cp "$here/../LICENSE" "$output/install/share/efc_interfaces/LICENSE"
cp "$here/../LICENSE" "$output/install/share/efc_arena_driver/LICENSE"
