FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir ".[gcp,gemini]"
ENV PORT=8080
CMD ["sh", "-c", "uvicorn --factory intake.main:create_app_from_env --host 0.0.0.0 --port ${PORT}"]
