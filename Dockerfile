# Use the official Playwright Python image.
# This image already has Python, Playwright, Chromium, and required system dependencies.
FROM mcr.microsoft.com/playwright/python:v1.44.0-jammy

# Keep Python logs visible in Railway logs
ENV PYTHONUNBUFFERED=1

# Set working directory
WORKDIR /app

# Copy dependency file first so Docker can cache this layer
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy the rest of the application
COPY . .

# Railway provides the real port through the PORT environment variable.
# 8000 is kept as a local fallback.
EXPOSE 8000

# Start the server.
# Important:
# - Use Railway's $PORT instead of hardcoding 8000.
# - Use one worker for now because each worker can start its own Playwright browser,
#   which increases memory usage on small hosting plans.
CMD sh -c "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"
