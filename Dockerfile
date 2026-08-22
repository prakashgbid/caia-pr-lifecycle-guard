FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY packages/or_delegate ./packages/or_delegate
EXPOSE 9170
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "9170"]
