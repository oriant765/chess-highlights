FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg stockfish fonts-dejavu-core libcairo2 libffi-dev shared-mime-info && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY worker.py .
ENV STOCKFISH_PATH=/usr/games/stockfish PYTHONUNBUFFERED=1
CMD ["python","worker.py"]
