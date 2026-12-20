# Standard library only: nothing to install at build or run time.
FROM python:3.12-slim
WORKDIR /app
COPY app.py ./
ENV PORT=8080 DATA_DIR=/data PYTHONUNBUFFERED=1
RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8080
CMD ["python", "-u", "app.py"]
