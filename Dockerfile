FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY vpatrol ./vpatrol
RUN pip install --no-cache-dir .
COPY config ./config
COPY lab ./lab

COPY deploy ./deploy
EXPOSE 8080
CMD ["python", "-m", "vpatrol.main"]
