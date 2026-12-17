# Build:  docker build --platform linux/amd64 -t halden-harness .
FROM --platform=linux/amd64 python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# To use other model names in the sandbox, create routing.sandbox.json before building: it replaces routing.json.
RUN if [ -f routing.sandbox.json ]; then cp routing.sandbox.json routing.json; fi
ENV MODE=factory PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# Sim Hours injects: PORT, SIMHOURS_MODEL_OPENAI_BASE_URL, SIMHOURS_MODEL_ANTHROPIC_BASE_URL, SIMHOURS_MODEL_API_KEY,
# SIMHOURS_BUDGET_USD, SIMHOURS_GIT_REMOTE, SIMHOURS_WORKDIR
CMD ["python", "entrypoint.py"]
