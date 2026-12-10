FROM python:3.13.9-slim-bookworm
WORKDIR /app
RUN pip install --no-cache-dir websockets==15.0.1
COPY app.py .
ENV LISTEN=0.0.0.0
USER 65532:65532
ENTRYPOINT ["python", "-I", "app.py"]
