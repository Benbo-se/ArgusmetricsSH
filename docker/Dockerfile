# Python slim image, for size. The version is the FROM line below.
FROM python:3.15-slim

# Set environment variables
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Set working directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y \
    gcc \
    postgresql-client \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements file
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY . .

# Create static files directory
RUN mkdir -p /app/static

# Expose port 8020
EXPOSE 8020

# Migrations run before the app starts (see entrypoint.sh); the compose
# `command:` (or the CMD below) is exec'd by the entrypoint afterwards.
RUN chmod +x /app/entrypoint.sh
ENTRYPOINT ["/app/entrypoint.sh"]
# No access log: nginx in front already writes one, without query strings.
# uvicorn's would repeat every request with the query intact, and the
# verification, reset and invitation links carry their tokens there.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8020", "--no-access-log"]
