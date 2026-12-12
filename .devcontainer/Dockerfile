# The toolchain of the dev shell (`nix/shell.nix`) for development without Nix,
# from the archive of the Ubuntu LTS of the devcontainers base image.
FROM mcr.microsoft.com/devcontainers/base:ubuntu26.04

# Ubuntu packages uv from 26.10 on, so it comes from Astral's image until then.
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /uvx /usr/local/bin/

RUN apt-get update \
  && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    jq \
    nodejs \
    npm \
    pandoc \
    poppler-utils \
    postgresql-18 \
    postgresql-18-pgvector \
    python3.14 \
    ripgrep \
    tesseract-ocr \
    tesseract-ocr-deu \
    tesseract-ocr-eng \
    tesseract-ocr-osd \
  && rm -rf /var/lib/apt/lists/*

# The development user owns the database as its superuser, which installs pgvector.
RUN service postgresql start \
  && su postgres -c "createuser --superuser vscode && createdb --owner vscode hivegent" \
  && service postgresql stop

# The bridge reads its secrets from credential files alone, like in the dev shell.
RUN install -d -o vscode -g vscode /home/vscode/credentials \
  && echo "postgresql:///hivegent?host=/var/run/postgresql" > /home/vscode/credentials/hivegent-bridge.POSTGRES_URL \
  && chown vscode:vscode /home/vscode/credentials/hivegent-bridge.POSTGRES_URL

# The workspace is a mount of its own, which uv cannot hard link into from its cache.
ENV UV_PYTHON=python3.14 \
  UV_PYTHON_DOWNLOADS=never \
  UV_LINK_MODE=copy \
  TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata \
  DOCLING_INFERENCE_COMPILE_TORCH_MODELS=0 \
  HIVEGENT_DB__URL=postgresql+psycopg:///hivegent?host=/var/run/postgresql \
  CREDENTIALS_DIRECTORY=/home/vscode/credentials
