FROM python:3.13-slim

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev libjpeg-dev libwebp-dev zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

RUN pip install uv

COPY pyproject.toml ./

RUN uv pip install --system -r pyproject.toml

COPY . .

CMD ["uv", "run", "python", "-m", "psychohelp.main"]
