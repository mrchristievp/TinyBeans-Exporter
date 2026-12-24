FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY tinybeans_backup.py nas.py review.py review.html ./
ENV PYTHONUNBUFFERED=1
CMD ["python", "nas.py"]
