# Running without Docker Compose

Docker Compose is the recommended method. For a standalone container:

```bash
docker build -t ai-devbox:local .
docker volume create ai_devbox_home

docker run -dit \
  --name ai-devbox \
  --privileged \
  --security-opt apparmor=unconfined \
  --security-opt seccomp=unconfined \
  --env-file .env \
  -p 3000:3000 \
  -p 3001:3001 \
  -p 5173:5173 \
  -v "${PWD}/workspace:/workspace" \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v ai_devbox_home:/root \
  ai-devbox:local
```

The Docker socket grants the container control over the host Docker daemon. Remove that mount if it is not needed.
