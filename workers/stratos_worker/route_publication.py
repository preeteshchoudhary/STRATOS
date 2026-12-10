"""Publish private route snapshots and consume router drain acknowledgements."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4


def write_snapshot(path, snapshot):
    path = Path(path)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as temporary:
        pending = Path(temporary.name)
        try:
            json.dump(snapshot, temporary)
            os.fchmod(temporary.fileno(), 0o640)
            temporary.flush()
            os.fsync(temporary.fileno())
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


class RoutePublisher:
    def __init__(self, route_path, acknowledgement_path, hostname=None, metrics_path=None):
        self.hostname = hostname
        self.route_path = Path(route_path)
        self.acknowledgement_path = Path(acknowledgement_path)
        self.metrics_path = Path(metrics_path) if metrics_path else None
        if self.route_path.resolve() == self.acknowledgement_path.resolve():
            raise ValueError("route and acknowledgement paths must be distinct")
        try:
            self.version = json.loads(self.route_path.read_text())["version"]
        except FileNotFoundError:
            self.version = 0
        self.snapshot = None
        self.projects = None
        self.acknowledged = False

    def reconcile(self, query, node):
        targets = query("SELECT read_private_route_targets(%s)", (node,))
        rollouts = query("SELECT read_canary_rollouts(%s)", (node,))
        if self.hostname is not None:
            targets = [target for target in targets if target["host"] == self.hostname]
            rollouts = [rollout for rollout in rollouts if rollout["hostname"] == self.hostname]
        canaries = {rollout["project"]: rollout for rollout in rollouts}
        projects = [(target["project"], target["deployment"]) for target in targets]
        routes = []
        for target in targets:
            rollout = canaries.get(target["project"])
            if rollout:
                baseline_factor = int(rollout["weights"][0]) * len(rollout["candidate_endpoints"])
                candidate_factor = int(rollout["weights"][1]) * len(rollout["baseline_endpoints"])
                endpoints = [
                    {"port": endpoint["port"], "weight": baseline_factor}
                    for endpoint in rollout["baseline_endpoints"]
                ] + [
                    {"port": endpoint["port"], "weight": candidate_factor}
                    for endpoint in rollout["candidate_endpoints"]
                ]
            else:
                endpoints = [{"port": endpoint["port"], "weight": 1}
                             for endpoint in target["endpoints"]]
            routes.append({
            "host": target["host"],
            "path": "/",
            "endpoints": endpoints,
            })
        if self.snapshot is None or routes != self.snapshot["routes"] or projects != self.projects:
            self.publish_routes(routes)
            self.projects = projects
        if not self.has_acknowledgement(self.snapshot):
            return
        if not self.acknowledged:
            for project, deployment in self.projects:
                if project not in canaries:
                    query("SELECT confirm_private_route(%s,%s,%s)", (node, project, deployment))
            for rollout in rollouts:
                query("SELECT set_canary_publication(%s,%s::smallint,%s)",
                      (rollout["deployment"], rollout["stage"], self.snapshot["publication"]))
            self.acknowledged = True
        self.analyze_canaries(query, rollouts)

    def analyze_canaries(self, query, rollouts):
        if not self.metrics_path:
            return
        for rollout in rollouts:
            publication = rollout.get("publication")
            if not publication or not self.snapshot or publication != self.snapshot["publication"]:
                continue
            sample = read_publication_metrics(self.metrics_path, self.route_path,
                                               self.acknowledgement_path, publication,
                                               rollout["baseline_endpoints"],
                                               rollout["candidate_endpoints"])
            if sample is None:
                continue
            query("SELECT analyze_canary_publication(%s,%s::smallint,%s,%s,%s,%s,%s)",
                  (rollout["deployment"], rollout["stage"], publication,
                   sample["candidate_requests"], sample["candidate_errors"],
                   sample["baseline_requests"], sample["baseline_errors"]))


    def publish_routes(self, routes):
        snapshot = {"version": self.version + 1, "routes": routes, "publication": uuid4().hex}
        write_snapshot(self.route_path, snapshot)
        self.snapshot = snapshot
        self.version = snapshot["version"]
        self.acknowledged = False
        return {"version": self.version, "publication": snapshot["publication"]}

    def has_acknowledgement(self, publication):
        try:
            ack = json.loads(self.acknowledgement_path.read_text())
        except FileNotFoundError:
            return False
        return ack == {key: publication[key] for key in ("version", "publication")}

    def rolling_route(self, hostname):
        if self.hostname is not None and self.hostname != hostname:
            raise ValueError("rolling request is outside the configured private route")
        current = json.loads(self.route_path.read_text())
        self.version = current["version"]
        return RollingRoute(self, current["routes"], hostname)


class RollingRoute:
    """Own one project route while preserving all other private routes."""

    def __init__(self, publisher, routes, hostname):
        self.publisher = publisher
        self.hostname = hostname
        self.others = [route for route in routes if route["host"] != hostname]

    def publish(self, endpoints):
        routes = list(self.others)
        if endpoints:
            routes.append({"host": self.hostname, "path": "/", "endpoints": [
                {"port": endpoint["port"], "weight": 1} for endpoint in endpoints
            ]})
        return self.publisher.publish_routes(sorted(routes, key=lambda route: route["host"]))

    def acknowledged(self, publication):
        return self.publisher.has_acknowledgement(publication)


def read_publication_metrics(metrics_path, route_path, acknowledgement_path, publication,
                             baseline_endpoints, candidate_endpoints, now=None, max_age=10):
    """Return request/error counts only for a fresh, acknowledged publication."""
    try:
        metrics = json.loads(Path(metrics_path).read_text())
        route = json.loads(Path(route_path).read_text())
        acknowledgement = json.loads(Path(acknowledgement_path).read_text())
        sampled_at = datetime.fromisoformat(metrics["sampled_at"].replace("Z", "+00:00"))
        current = now or datetime.now(timezone.utc)
        age = (current - sampled_at).total_seconds()
        ack_written = datetime.fromtimestamp(Path(acknowledgement_path).stat().st_mtime,
                                             timezone.utc)
        if (age < -2 or age > max_age or sampled_at < ack_written
                or metrics["publication"] != publication):
            return None
        expected = {"version": route["version"], "publication": publication}
        if route["publication"] != publication or acknowledgement != expected:
            return None
        if metrics["version"] != route["version"]:
            return None
        by_port = {int(item["port"]): item for item in metrics["backends"]}
        def totals(endpoints):
            counters = [by_port[int(endpoint["port"])] for endpoint in endpoints]
            requests = sum(int(item["requests"]) for item in counters)
            errors = sum(int(item["upstream_failures"]) for item in counters)
            if requests < 0 or errors < 0 or errors > requests:
                raise ValueError("invalid router counters")
            return requests, errors
        baseline_requests, baseline_errors = totals(baseline_endpoints)
        candidate_requests, candidate_errors = totals(candidate_endpoints)
        return {"baseline_requests": baseline_requests, "baseline_errors": baseline_errors,
                "candidate_requests": candidate_requests, "candidate_errors": candidate_errors}
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None
