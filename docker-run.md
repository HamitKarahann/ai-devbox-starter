# Running without Docker Compose

Docker Compose is the recommended way to run the devbox. The standalone image
build requires BuildKit. Run these commands from the repository root. Choose
a container name and a home volume for each installation. The defaults below
reuse the original standalone home. The initializer returns the same hostname
that Compose uses for this checkout.

```bash
devbox_hostname=$(./scripts/init-devbox.sh)
devbox_name=ai-devbox
home_volume=ai_devbox_home
DOCKER_BUILDKIT=1 docker build -t "$devbox_name:local" .
docker volume create "$home_volume"

docker run -dit \
  --name "$devbox_name" \
  --hostname "$devbox_hostname" \
  --privileged \
  --security-opt apparmor=unconfined \
  --security-opt seccomp=unconfined \
  --env-file .devbox/credentials.env \
  --tmpfs /run/devbox:mode=1777 \
  -p 3000:3000 \
  -p 3001:3001 \
  -p 5173:5173 \
  -v "${PWD}/workspace:/workspace" \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v "$home_volume:/root" \
  "$devbox_name:local"
docker exec "$devbox_name" timeout 120 sh -c '
  marker=/run/devbox/ready
  until test -d "$marker" && test ! -L "$marker" && /usr/bin/test -O "$marker"; do sleep 1; done'
```

The image contains the tools at startup. Use
`DOCKER_BUILDKIT=1 docker build --pull --no-cache -t "$devbox_name:local" .` to
refresh them, then recreate the container with the same hostname, workspace
and home volume. For credentials from an older installation, follow the
authentication migration steps in the [README](README.md#authentication).

The Docker socket grants the container control over the host Docker daemon. Remove that mount if it is not needed.
