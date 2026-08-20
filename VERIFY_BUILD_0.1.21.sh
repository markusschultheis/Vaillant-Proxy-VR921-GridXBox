#!/bin/sh
set -eu
IMAGE="${1:-vaillant-gridx-bridge:0.1.21}"

echo "Checking image: $IMAGE"
VERSION=$(sudo docker run --rm --entrypoint python "$IMAGE" -c 'import vaillant_gridx_bridge as v; print(v.__version__)')
echo "Installed package version: $VERSION"
[ "$VERSION" = "0.1.21" ] || {
  echo "ERROR: expected 0.1.21, got $VERSION" >&2
  exit 21
}

LABEL=$(sudo docker image inspect "$IMAGE" --format '{{ index .Config.Labels "org.opencontainers.image.version" }}')
echo "OCI image version label: $LABEL"
[ "$LABEL" = "0.1.21" ] || {
  echo "ERROR: expected image label 0.1.21, got $LABEL" >&2
  exit 22
}

echo "OK: Docker image is vaillant-gridx-bridge 0.1.21"
