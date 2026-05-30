# Use the official Playwright Python image.
# This image already has Python, Playwright, and Chromium pre-installed.
# No manual browser installation needed.
FROM mcr.microsoft.com/playwright/python:v1.44.0-jammy

# Set working directory
WORKDIR /app

# Copy dependency file first (allows Docker to cache this layer)
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy the rest of the application
COPY . .

# Expose the port the app runs on
EXPOSE 8000

# Start the server
# - host 0.0.0.0 makes it accessible from outside the container
# - workers 2 allows two concurrent render requests
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
