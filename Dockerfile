FROM python:3.10-slim

# Install system dependencies
RUN apt-get update && \
    apt-get install -y --no-install-recommends libopus0 ffmpeg locales tzdata && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Italian time for the assistant ("che ore sono?") and the board clock
ENV TZ=Europe/Rome

# Copy requirements and install
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application files
COPY . .
# Render's disk is new at every start: without this the server's own code would be compiled each time
RUN python -m compileall -q .

# Expose ports (8000 for WebSocket, 8003 for HTTP/OTA)
EXPOSE 8000 8003

CMD ["python", "app.py"]
