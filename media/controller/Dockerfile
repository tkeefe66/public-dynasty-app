FROM node:22-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends util-linux ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY media/controller/package*.json ./
RUN npm ci --omit=dev --ignore-scripts
COPY media/controller/*.mjs media/controller/bootstrap.py ./
# The worker image is pinned, so its own copy of this code only changes when the
# image is rebuilt. bootstrap.py lays these files over it instead. Same files as
# media/Dockerfile copies; packages and the speech model stay the image's.
COPY media/*.py worker/media/
COPY media/render/render.cjs media/render/scene.js media/render/style.css media/render/index.html worker/media/render/
COPY api/app/services/recap_video/audio.py api/app/services/recap_video/elevenlabs.py worker/api/app/services/recap_video/
CMD ["flock", "-n", "-E", "0", "/state/recap-controller.lock", "node", "main.mjs"]
