FROM python:3.12-slim
WORKDIR /app
COPY server.py tv.html play.html host.html config.json questions.json ./
ENV MODE=hosted
CMD ["python","server.py"]
