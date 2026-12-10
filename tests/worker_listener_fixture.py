"""Disposable worker listener used to inject a PostgreSQL disconnect."""
import json
import os
from pathlib import Path
import threading
from tempfile import NamedTemporaryFile

import psycopg
from stratos_worker.worker import job_notifications

STATE = Path("/state/events.json")
lock = threading.Lock()
listens = 0
received = []


def persist():
    with lock:
        data = {"listens": listens, "notifications": list(received)}
    with NamedTemporaryFile(mode="w", dir=STATE.parent, delete=False) as pending:
        json.dump(data, pending)
        name = pending.name
    os.replace(name, STATE)


class TrackingConnection(psycopg.Connection):
    def execute(self, query, *args, **kwargs):
        result = super().execute(query, *args, **kwargs)
        global listens
        if query.startswith("LISTEN "):
            with lock:
                listens += 1
            persist()
        return result

    def notifies(self, **options):
        for notification in super().notifies(**options):
            with lock:
                received.append({"channel": notification.channel, "payload": notification.payload})
            persist()
            yield notification


def connect(**options):
    return TrackingConnection.connect(
        host=os.environ["PGHOST"], port=os.environ["PGPORT"], dbname=os.environ["PGDATABASE"],
        user=os.environ["PGUSER"], password=os.environ["PGPASSWORD"], sslmode="disable", **options)


persist()
with job_notifications("runtime", connect, psycopg.Error, threading.Event()) as wait:
    while True:
        wait()
