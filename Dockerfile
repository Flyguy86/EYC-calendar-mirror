FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Set TZ for consistent timestamps (optional)
ENV TZ=America/Los_Angeles

WORKDIR /app

# System deps (add any you need later)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl && \
    rm -rf /var/lib/apt/lists/*

# Install Python deps first (better build cache)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the app
COPY . .

# Make sure entrypoint is executable
RUN chmod +x /app/entrypoint.sh

# Default command: hourly runner
CMD ["/app/entrypoint.sh"]

