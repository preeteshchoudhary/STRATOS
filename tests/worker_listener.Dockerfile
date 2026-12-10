FROM python:3.13-slim
WORKDIR /app
COPY workers/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY workers/stratos_worker ./stratos_worker
COPY tests/worker_listener_fixture.py ./worker_listener_fixture.py
ENTRYPOINT ["python", "worker_listener_fixture.py"]
