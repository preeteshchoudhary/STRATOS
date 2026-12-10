import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"workers"))
from stratos_worker import build, runtime, source
from stratos_worker.process import OperationError, cancellation, run
from stratos_worker.route_publication import RoutePublisher, read_publication_metrics, write_snapshot
from stratos_worker.worker import database_interrupted, job_notifications


class JobNotifications(unittest.TestCase):
    def test_database_outages_are_distinct_from_invalid_worker_requests(self):
        for state in (None, "08006", "08007", "57P01", "57P03"):
            with self.subTest(state=state):
                self.assertTrue(database_interrupted(Mock(sqlstate=state)))
        for state in ("42501", "57014", "42P01", "40001"):
            with self.subTest(state=state):
                self.assertFalse(database_interrupted(Mock(sqlstate=state)))

    def test_worker_subscribes_then_wakes_without_sleeping(self):
        connection = Mock()
        connection.notifies.return_value = (value for value in [None])
        stop = Mock()
        stop.is_set.return_value = False

        with job_notifications("build", Mock(return_value=connection), OSError, stop) as wait:
            wait()
            connection.execute.assert_called_once_with("LISTEN stratos_build_jobs")
            connection.notifies.assert_not_called()
            wait()
            connection.notifies.assert_called_once_with(timeout=1, stop_after=1)
            stop.wait.assert_not_called()

        connection.close.assert_called_once()

    def test_failed_listener_falls_back_to_polling_and_reconnects(self):
        first, second = Mock(), Mock()
        first.notifies.side_effect = OSError
        connect = Mock(side_effect=[first, second])
        stop = Mock()
        stop.is_set.return_value = False

        with job_notifications("runtime", connect, OSError, stop) as wait:
            wait()
            wait()
            stop.wait.assert_called_once_with(1)
            first.close.assert_called_once()
            wait()
            second.execute.assert_called_once_with("LISTEN stratos_runtime_jobs")

        second.close.assert_called_once()


class GitSource(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "fixture"
        self.repo.mkdir()
        self.git("init","--quiet","--template=")

    def git(self,*args):
        return subprocess.check_output(["git","-C",str(self.repo),"-c","user.name=Fixture",
            "-c","user.email=fixture@localhost","-c","commit.gpgsign=false",*args]).decode().strip()

    def commit(self,text):
        (self.repo/"answer.txt").write_text(text)
        self.git("add",".")
        self.git("commit","--quiet","-m","fixture")
        return self.git("rev-parse","HEAD")

    def test_materializes_old_commit_after_branch_moves(self):
        old = self.commit("first")
        self.commit("second")
        target, first_hash = source.materialize(self.repo,old,self.root/"first")
        _, repeated_hash = source.materialize(self.repo,old,self.root/"second")
        self.assertEqual((target/"answer.txt").read_text(),"first")
        self.assertEqual(first_hash,repeated_hash)
        self.assertFalse((target/".git").exists())

    def test_symlink_rejected(self):
        (self.repo/"linked").symlink_to("answer.txt")
        commit = self.commit("x")
        with self.assertRaisesRegex(OperationError,"symlinks"):
            source.materialize(self.repo,commit,self.root/"tree")

    def test_tree_budget(self):
        commit = self.commit("five!")
        with patch.object(source,"MAX_TREE",4), self.assertRaisesRegex(OperationError,"budget"):
            source.materialize(self.repo,commit,self.root/"tree")

    def test_source_identity(self):
        sha = "1"*40
        self.assertEqual(source.validated_url("example/fixture",sha),"https://github.com/example/fixture.git")
        for bad in ["file:///tmp/repo","a/b/c","https://127.0.0.1","x/y?x=1","x/../a","-flag/x"]:
            with self.subTest(bad=bad), self.assertRaises(OperationError):
                source.validated_url(bad,sha)
        with self.assertRaises(OperationError):
            source.validated_url("a/b","main")


class BuildPolicy(unittest.TestCase):
    def validate(self,text,bases=()):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp)
            (p/"Dockerfile").write_text(text)
            return build.check_dockerfile(p,set(bases))

    def test_immutable_base(self):
        base = "python@sha256:"+"a"*64
        data = f"FROM {base}\nCOPY app /app\nENTRYPOINT [\"/app\"]\n"
        self.assertEqual(self.validate(data,[base]),hashlib.sha256(data.encode()).hexdigest())

    def test_reject_mutable_base_or_remote_input(self):
        for line in ["FROM alpine:latest","FROM scratch\nADD https://example.org/f /f",
                     "#syntax=docker/dockerfile:latest\nFROM scratch","FROM scratch\nFROM scratch",
                     "FROM scratch\nCOPY --from=foo:latest /x /x"]:
            with self.subTest(line=line),self.assertRaises(OperationError):
                self.validate(line)

    def test_registry_namespace(self):
        tenant,project = str(uuid4()),str(uuid4())
        self.assertEqual(build.image_repository("registry.local:5000/team",tenant,project),
                         f"registry.local:5000/team/{tenant}/{project}")
        for bad in ["https://example.org/path","a/b@sha256:123","--settings","a/b,option=true"]:
            with self.assertRaises(OperationError):
                build.image_repository(bad,tenant,project)

    def test_worker_secret_environment(self):
        with patch.dict(os.environ,{"PGPASSWORD":"test-db-secret","COSIGN_PASSWORD":"test-secret"}):
            self.assertNotIn("PGPASSWORD",build.tool_environment())
            self.assertNotIn("COSIGN_PASSWORD",build.tool_environment())
            self.assertNotIn("PGPASSWORD",source.git_env(Path("/tmp")))


class BoundedProcesses(unittest.TestCase):
    def test_capture(self):
        self.assertEqual(run([sys.executable,"-c","print('ok')"]),b"ok\n")

    def test_output_cap(self):
        with self.assertRaisesRegex(OperationError,"limit"):
            run([sys.executable,"-c","print('x'*1024)"],maximum=32)

    def test_deadline(self):
        with self.assertRaisesRegex(OperationError,"deadline"):
            run([sys.executable,"-c","import time;time.sleep(5)"],timeout=0.10)

    def test_cancellation(self):
        token = cancellation.set(lambda:True)
        try:
            with self.assertRaisesRegex(OperationError,"cancelled"):
                run([sys.executable,"-c","import time;time.sleep(5)"])
        finally:
            cancellation.reset(token)


class RuntimePolicy(unittest.TestCase):
    def test_limits(self):
        args = runtime.resource_args({"replicas":2,"cpu_millis":250,"memory_mib":64})
        self.assertEqual(args[args.index("--cpus")+1],"0.250")
        for opt,value in [("--memory","64m"),("--memory-swap","64m"),("--cap-drop","ALL"),("--user","65532:65532")]:
            self.assertEqual(args[args.index(opt)+1],value)
        self.assertIn("--read-only",args)

    def test_excessive_resources(self):
        with self.assertRaises(OperationError):
            runtime.resource_args({"replicas":21,"cpu_millis":500,"memory_mib":64})

    def test_tenant_ownership(self):
        job = {k:str(uuid4()) for k in ("id","tenant_id","project_id")}
        expected = runtime.labels(job)
        self.assertTrue(runtime.owned(expected,expected))
        self.assertFalse(runtime.owned({**expected,"stratos.tenant":str(uuid4())},expected))

    def test_image_is_validated_before_engine_or_verifier(self):
        job = {k:str(uuid4()) for k in ("id","tenant_id","project_id")}
        job["image_ref"] = "registry.local/other:latest"
        with patch.dict(os.environ,{"STRATOS_REGISTRY":"registry.local/team"}),self.assertRaisesRegex(OperationError,"immutable"):
            runtime.launch(None,job,lambda *_:None)


class BuildProgress(unittest.TestCase):
    def test_sensitive_fields_are_dropped_and_progress_is_deduplicated(self):
        import json
        from stratos_worker.progress import Progress
        observed = []
        collector = Progress(lambda state, reason: observed.append((state,reason)))
        digest = "sha256:" + "a"*64
        record = json.dumps({"vertexes":[{"digest":digest,"name":"sensitive argument","started":"time"}],
                             "logs":[{"data":"sensitive output"}]}).encode()+b"\n"
        collector.feed(record[:20])
        collector.feed(record[20:]+record)
        self.assertEqual(observed,[("BUILD_PROGRESS","vertex "+digest+" started")])

    def test_build_failure_is_classified_after_event_budget_without_emitting_raw_error(self):
        from stratos_worker.progress import Progress
        progress = Progress(self.fail, limit=0)
        progress.feed(b'{"Vertexes":[{"Error":"x509: private test string"}]}\n')
        self.assertEqual(progress.failure, "TLS certificate verification failed")
        progress.feed(b"error: failed to push https://private:secret@example: connection refused\n")
        self.assertEqual(progress.failure, "image push: connection refused")

    def test_oversized_event_and_event_budget(self):
        import json
        from stratos_worker.progress import Progress
        observed = []
        receiver = Progress(lambda *event:observed.append(event),limit=1)
        receiver.feed(b"x"*70000+b"\n")
        for suffix in ["a","b"]:
            receiver.feed(json.dumps({"vertexes":[{"digest":"sha256:"+suffix*64,"completed":"time"}]}).encode()+b"\n")
        self.assertEqual(len(observed),1)


class LiveAcceptanceEvidence(unittest.TestCase):
    def test_runtime_limits_must_match_observed_configuration(self):
        from stratos_worker.acceptance import resource_check
        spec = {"memory_mib": 128, "cpu_millis": 250}
        host = {"NanoCpus": 250000000, "Memory": 128 << 20, "MemorySwap": 128 << 20,
                "PidsLimit": 64, "ReadonlyRootfs": True, "Privileged": False, "CapDrop": ["ALL"]}
        item = {"HostConfig": host, "Image": "expected", "State": {"Running": True},
                "Config": {"User": "65532:65532"}}
        resource_check(item, spec, "expected")
        host["NanoCpus"] = 0
        with self.assertRaises(RuntimeError):
            resource_check(item, spec, "expected")


class SignedImport(unittest.TestCase):
    def test_accepts_only_verified_platform_identifiers(self):
        manifest, config, other = ["sha256:" + char*64 for char in "abc"]
        item = {"Os":"linux","Architecture":"arm64","Config":{}}
        for identity in (manifest,config):
            self.assertEqual(runtime.verified_local_image(dict(item,Id=identity),manifest,config),identity)
        for change in ({"Id":other},{"Architecture":"amd64"},{"Config":{"Volumes":{"/data":{}}}}):
            with self.assertRaises(OperationError):
                runtime.verified_local_image({**item,"Id":config,**change},manifest,config)


class PrivateIngress(unittest.TestCase):
    def test_start_failure_reports_category_without_daemon_stderr(self):
        from unittest.mock import Mock
        from stratos_worker.process import CommandFailed

        engine = Mock(spec=runtime.Engine)
        for chunks, category in (
            ([b"Error: address already ", b"in use: private-value"], "loopback port already in use"),
            ([b"Error: private-value"], "unclassified Docker error"),
        ):
            with self.subTest(category=category):
                def fail(*args, stderr_sink):
                    for chunk in chunks:
                        stderr_sink(chunk)
                    raise CommandFailed("docker", 1, b"private-stdout")

                engine.call.side_effect = fail
                with self.assertRaises(OperationError) as failure:
                    runtime.Engine.start(engine, "relay", component="private ingress relay")
                self.assertEqual(str(failure.exception),
                                 f"private ingress relay start failed (Docker exit 1): {category}")

    def test_endpoint_requires_one_ipv4_loopback_binding(self):
        binding = {"HostIp": "127.0.0.1", "HostPort": "32123"}
        def endpoint(bindings):
            return runtime.loopback_port({"NetworkSettings": {"Ports": {"8080/tcp": bindings}}}, 8080)

        self.assertEqual(endpoint([binding]), 32123)
        for bindings in (None, [], [binding, binding], [dict(binding, HostIp="0.0.0.0")]):
            with self.subTest(bindings=bindings), self.assertRaises(OperationError):
                endpoint(bindings)

    def test_attached_replica_fails_closed_before_relay(self):
        from unittest.mock import Mock
        engine = Mock(spec=runtime.Engine)
        job = {key: str(uuid4()) for key in ("tenant_id", "project_id", "id")}
        item = {"Id": "replica", "Image": "image", "State": {"Status": "running", "Running": True},
                "Config": {"Labels": {**runtime.labels(job), "stratos.replica": "0"}},
                "NetworkSettings": {"Networks": {"app": {"NetworkID": "private"},
                                                "other": {"NetworkID": "foreign"}}}}
        engine.existing.return_value = engine.inspect.return_value = item
        with self.assertRaisesRegex(OperationError, "unexpected network"):
            runtime.Engine.workload(engine, job, 0, "private", "image", "image", 8081)
        engine.relay.assert_not_called()


class RoutePublication(unittest.TestCase):
    def test_worker_confirms_only_current_publication(self):
        import json

        with tempfile.TemporaryDirectory() as folder:
            route_file = Path(folder) / "routes.json"
            ack_file = Path(folder) / "ack.json"
            publisher = RoutePublisher(route_file, ack_file)
            target = {"host": "sample.stratos.test", "project": "project", "deployment": "one",
                      "endpoints": [{"port": 18081}]}
            confirmations = []

            def query(sql, args):
                if "read_private_route_targets" in sql:
                    return [target]
                if "read_canary_rollouts" in sql:
                    return []
                confirmations.append(args)
                return True

            publisher.reconcile(query, "node")
            first = json.loads(route_file.read_text())
            target["deployment"] = "two"
            publisher.reconcile(query, "node")
            second = json.loads(route_file.read_text())
            self.assertGreater(second["version"], first["version"])
            write_snapshot(ack_file, {key: first[key] for key in ("version", "publication")})
            publisher.reconcile(query, "node")
            self.assertEqual(confirmations, [])
            write_snapshot(ack_file, {key: second[key] for key in ("version", "publication")})
            publisher.reconcile(query, "node")
            publisher.reconcile(query, "node")
            self.assertEqual(confirmations, [("node", "project", "two")])

    def test_canary_publishes_weighted_endpoints_and_waits_for_router_ack(self):
        import json

        with tempfile.TemporaryDirectory() as folder:
            route_file = Path(folder) / "routes.json"
            ack_file = Path(folder) / "ack.json"
            rollout = {"deployment": "candidate", "project": "project", "hostname": "sample.stratos.test",
                       "stage": 1, "weights": [90, 10], "publication": None, "sample_size": 20,
                       "max_error_rate": 0.05, "baseline_endpoints": [{"port": 18081}, {"port": 18082}],
                       "candidate_endpoints": [{"port": 18083}, {"port": 18084}]}
            target = {"host": rollout["hostname"], "project": "project", "deployment": "baseline",
                      "endpoints": rollout["baseline_endpoints"]}
            calls = []
            def query(sql, args):
                if "read_private_route_targets" in sql:
                    return [target]
                if "read_canary_rollouts" in sql:
                    return [rollout]
                calls.append((sql, args))
                return True

            publisher = RoutePublisher(route_file, ack_file, metrics_path=Path(folder) / "metrics.json")
            publisher.reconcile(query, "node")
            routes = json.loads(route_file.read_text())["routes"]
            self.assertEqual([endpoint["weight"] for endpoint in routes[0]["endpoints"]],
                             [180, 180, 20, 20])
            self.assertFalse(any("confirm_private_route" in sql for sql, _ in calls))
            self.assertFalse(any("set_canary_publication" in sql for sql, _ in calls))
            publication = publisher.snapshot
            write_snapshot(ack_file, {key: publication[key] for key in ("version", "publication")})
            publisher.reconcile(query, "node")
            self.assertTrue(any("set_canary_publication" in sql for sql, _ in calls))
            self.assertFalse(any("analyze_canary_publication" in sql for sql, _ in calls))

    def test_telemetry_requires_fresh_acknowledged_current_publication(self):
        import json
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as folder:
            route = Path(folder) / "routes.json"
            ack = Path(folder) / "ack.json"
            metrics = Path(folder) / "metrics.json"
            publication = "a" * 32
            now = datetime.now(timezone.utc) + timedelta(seconds=1)
            write_snapshot(route, {"version": 7, "publication": publication, "routes": []})
            write_snapshot(ack, {"version": 7, "publication": publication})
            metrics.write_text(json.dumps({"version": 7, "publication": publication,
                "sampled_at": now.isoformat(), "backends": [
                    {"port": 18081, "requests": 21, "upstream_failures": 1},
                    {"port": 18082, "requests": 25, "upstream_failures": 0}]}))
            endpoints = [{"port": 18081}, {"port": 18082}]
            sample = read_publication_metrics(metrics, route, ack, publication,
                                              [{"port": 18081}], [{"port": 18082}], now=now)
            self.assertEqual(sample, {"baseline_requests": 21, "baseline_errors": 1,
                                      "candidate_requests": 25, "candidate_errors": 0})
            self.assertIsNone(read_publication_metrics(metrics, route, ack, "b" * 32,
                                                       endpoints, endpoints, now=now))
            old = now - timedelta(seconds=30)
            metrics.write_text(json.dumps({"version": 7, "publication": publication,
                "sampled_at": old.isoformat(), "backends": []}))
            self.assertIsNone(read_publication_metrics(metrics, route, ack, publication,
                                                       endpoints, endpoints, now=now))


class RollingRoutePublication(unittest.TestCase):
    def test_rolling_route_changes_only_its_project_and_binds_ack(self):
        import json

        from stratos_worker.route_publication import RoutePublisher, write_snapshot

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "routes.json"
            ack = Path(directory) / "ack.json"
            other = {"host": "other.stratos.test", "path": "/",
                     "endpoints": [{"port": 18081, "weight": 1}]}
            publisher = RoutePublisher(path, ack)
            previous = publisher.publish_routes([other])
            route = publisher.rolling_route("app.stratos.test")
            current = route.publish([{"port": 18082}, {"port": 18083}])
            write_snapshot(ack, previous)
            self.assertFalse(route.acknowledged(current))
            report = json.loads(path.read_text())
            self.assertIn(other, report["routes"])
            self.assertGreater(current["version"], previous["version"])
            write_snapshot(ack, current)
            self.assertTrue(route.acknowledged(current))


class RollingReleasePolicy(unittest.TestCase):
    def test_surge_readiness_drain_and_timeout(self):
        from stratos_worker.rolling import Action, Decision, Drain, Observation, Policy, next_step

        policy = Policy(2, 1, 0, 3, 60, 2)
        active = {"old-a": True, "old-b": True}

        def decide(now, old=active, new=(), draining=None):
            return next_step(policy, Observation(0, now, old, new, draining or {}))

        self.assertEqual(decide(0), Decision(Action.START_NEW))
        self.assertEqual(decide(4, new=(None,)), Decision(Action.WAIT))
        self.assertEqual(decide(4, new=(3,)), Decision(Action.WAIT))
        self.assertEqual(decide(6, new=(3,)), Decision(Action.WITHDRAW_OLD, "old-a"))
        remaining = {"old-b": True}
        self.assertEqual(decide(9, remaining, (3,), {"old-a": Drain(6, False)}), Decision(Action.WAIT))
        self.assertEqual(decide(7, remaining, (3,), {"old-a": Drain(6, True)}), Decision(Action.WAIT))
        self.assertEqual(decide(8, remaining, (3,), {"old-a": Drain(6, True)}),
                         Decision(Action.STOP_DRAINED_OLD, "old-a"))
        self.assertEqual(decide(8, remaining, (3,)), Decision(Action.START_NEW))
        self.assertEqual(decide(60, remaining, (3,), {"old-a": Drain(6, False)}),
                         Decision(Action.TIMED_OUT))
        self.assertEqual(decide(20, {}, (3, 13)), Decision(Action.COMPLETE))

    def test_zero_surge_spends_at_most_the_unavailable_budget(self):
        from stratos_worker.rolling import Action, Decision, Observation, Policy, next_step

        policy = Policy(2, 0, 1, 0, 60, 0)
        self.assertEqual(next_step(policy, Observation(0, 0, {"a": True, "b": True}, (), {})),
                         Decision(Action.WITHDRAW_OLD, "a"))
        self.assertEqual(next_step(policy, Observation(0, 1, {"b": True}, (), {})),
                         Decision(Action.START_NEW))
        self.assertEqual(next_step(policy, Observation(0, 2, {"b": True}, (None,), {})),
                         Decision(Action.WAIT))

    def test_runtime_actions_follow_acknowledged_route_order(self):
        from stratos_worker.rolling import Policy, execute

        class Surface:
            def __init__(self):
                self.events = []
                self.clock = 0

            def ready(self, endpoint):
                return True

            def start(self, index):
                self.events.append(("start", index))
                return f"new-{index}"

            def publish(self, endpoints):
                self.events.append(("publish", tuple(endpoints)))
                return len(self.events)

            def acknowledged(self, publication):
                self.events.append(("ack", publication))
                return True

            def stop(self, replica):
                self.events.append(("stop", replica))

            def wait(self, seconds):
                self.clock += seconds

        surface = Surface()
        result = execute(Policy(2, 1, 0, 0.5, 30, 0.5), surface,
                         {"a": "old-a", "b": "old-b"},
                         monotonic=lambda: surface.clock, wait=surface.wait)
        self.assertEqual(result.endpoints, ("new-0", "new-1"))
        self.assertEqual(result.peak_replicas, 3)
        self.assertEqual(surface.events, [
            ("start", 0), ("publish", ("old-b", "new-0")), ("ack", 2), ("stop", "a"),
            ("start", 1), ("publish", ("new-0", "new-1")), ("ack", 6), ("stop", "b"),
        ])

    def test_runtime_never_stops_without_router_ack(self):
        from stratos_worker.rolling import Policy, execute

        class UnresponsiveRouter:
            def ready(self, endpoint):
                return True

            def start(self, index):
                return "new"

            def publish(self, endpoints):
                return "pending"

            def acknowledged(self, publication):
                return False

            def stop(self, replica):
                raise AssertionError("shutdown without drain acknowledgement")

        ticks = [0]

        def wait(seconds):
            ticks[0] += seconds

        with self.assertRaises(TimeoutError):
            execute(Policy(1, 1, 0, 0, 1, 0), UnresponsiveRouter(), {"a": "old"},
                    monotonic=lambda: ticks[0], wait=wait)

    def test_controller_restart_resumes_pending_drain_without_another_start(self):
        from stratos_worker.rolling import Policy, RollingCheckpoint, execute

        class Interrupted(RuntimeError):
            pass

        class Surface:
            def __init__(self):
                self.ack = False
                self.actions = []

            def ready(self, endpoint):
                return True

            def start(self, index):
                self.actions.append(("start", index))
                return {"port": 18002}

            def publish(self, endpoints):
                self.actions.append(("publish", endpoints))
                return {"version": 2, "publication": "new"}

            def acknowledged(self, publication):
                self.actions.append(("lookup", publication["version"]))
                return self.ack

            def stop(self, replica):
                self.actions.append(("stop", replica))

        def interrupt(_):
            raise Interrupted

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rolling.json"
            policy = Policy(1, 1, 0, 0, 60, 0)
            scope = {"old": "first", "candidate": "second"}
            old = {"0": {"port": 18001}}
            surface = Surface()
            with self.assertRaises(Interrupted):
                execute(policy, surface, old, monotonic=lambda: 5, wait=interrupt,
                        checkpoint=RollingCheckpoint(path, scope, "boot-one"))
            self.assertEqual(surface.actions, [
                ("start", 0), ("publish", [{"port": 18002}]), ("lookup", 2),
            ])
            with self.assertRaisesRegex(ValueError, "node boot"):
                execute(policy, surface, old, monotonic=lambda: 6, wait=interrupt,
                        checkpoint=RollingCheckpoint(path, scope, "boot-two"))
            surface.actions.clear()
            surface.ack = True
            result = execute(policy, surface, old, monotonic=lambda: 6, wait=interrupt,
                             checkpoint=RollingCheckpoint(path, scope, "boot-one"))
            self.assertEqual(surface.actions, [("lookup", 2), ("stop", "0")])
            self.assertEqual(result.endpoints, ({"port": 18002},))
            self.assertEqual(result.peak_replicas, 2)


class CrashLoopRecovery(unittest.TestCase):
    def test_exit_identity_and_replica_exit_parsing(self):
        deployment = str(uuid4())
        item = {
            "Id": "a" * 64,
            "State": {"Running": False, "Status": "exited", "FinishedAt": "2026-12-10T01:02:03.123456789Z"},
            "Config": {"Labels": {"stratos.managed": "true", "stratos.deployment": deployment, "stratos.replica": "1"}},
        }
        parsed = runtime.replica_exit(item)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["deployment"], deployment)
        self.assertEqual(parsed["index"], 1)
        self.assertEqual(parsed["role"], "")
        self.assertRegex(parsed["exit"], r"^[0-9a-f]{12}:[0-9]{1,20}$")
        self.assertIsNone(runtime.replica_exit({**item, "State": {"Running": True, "FinishedAt": "2026-12-10T01:02:03Z"}}))
        self.assertIsNone(runtime.replica_exit({**item, "Config": {"Labels": {"stratos.managed": "false"}}}))

    def test_reconcile_exits_handles_backoff_ingress_port_refresh_and_exhaustion(self):
        deployment = str(uuid4())
        node = str(uuid4())
        engine = Mock(spec=runtime.Engine)
        engine.exited_replicas.return_value = [
            {"deployment": deployment, "index": 0, "role": "ingress", "exit": "abcdef012345:100"},
            {"deployment": deployment, "index": 1, "role": "", "exit": "fedcba543210:200"},
        ]
        engine.restart_replica.side_effect = [33001, OperationError("start failed")]
        calls = []

        def query(sql, params):
            calls.append((sql, params))
            if "observe_replica_exit" in sql:
                return "restart"
            if "claim_replica_restart" in sql:
                return "claimed" if params[2] == 0 else "exhausted"
            if "update_replica_endpoint" in sql:
                return True
            if "record_replica_restart_failure" in sql:
                return "rollback"
            raise AssertionError(f"unexpected query: {sql}")

        outcomes = runtime.reconcile_exits(engine, query, node)
        self.assertEqual(outcomes, ["restarted", "rollback"])
        self.assertTrue(any("update_replica_endpoint" in sql and params == (node, deployment, 0, 33001)
                            for sql, params in calls))
        self.assertTrue(any("record_replica_restart_failure" in sql and params[2] == 1
                            for sql, params in calls))

    def test_rolling_runtime_surface_forwards_env_vars(self):
        from stratos_worker import rolling_runtime

        engine = Mock(spec=runtime.Engine)
        engine.workload.return_value = {"container": "c1", "port": 18099}
        job = {"id": str(uuid4()), "tenant_id": str(uuid4()), "project_id": str(uuid4()),
               "replicas": 1, "cpu_millis": 250, "memory_mib": 128,
               "image_ref": "127.0.0.1:5443/stratos/app@sha256:" + "a" * 64}
        with patch.object(rolling_runtime, "prepare_release", return_value=("net", job["image_ref"], "sha256:" + "b" * 64, 8081)):
            surface = rolling_runtime.RuntimeSurface(engine, job, job, Mock(), lambda *_: None, None,
                                                     env_vars={"APP_SECRET": "topsecret"})
            surface.start(0)
        self.assertEqual(engine.workload.call_args.kwargs.get("env_vars"), {"APP_SECRET": "topsecret"})


class ReportOutputPaths(unittest.TestCase):
    def test_acceptance_write_result_json_creates_missing_directories(self):
        import json
        import sys
        tests_dir = str(ROOT / "tests")
        if tests_dir not in sys.path:
            sys.path.insert(0, tests_dir)
        import acceptance

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / ".stratos-results" / "nested" / "canary-http-demo.json"
            self.assertFalse(target.parent.exists())
            acceptance.write_result_json(target, {"result": "passed", "count": 2})
            self.assertTrue(target.is_file())
            self.assertEqual(json.loads(target.read_text()), {"result": "passed", "count": 2})

    def test_all_stratos_results_writers_initialize_parent_directory(self):
        for rel in (
            "tests/acceptance.py",
            "scripts/verify.py",
            "scripts/benchmark_platform.py",
            "scripts/benchmark_autoscale.py",
            "verification/canary_model.py",
            "verification/placement_model.py",
            "verification/recovery_model.py",
            "verification/autoscale_model.py",
        ):
            src = (ROOT / rel).read_text()
            self.assertIn(".stratos-results", src, rel)
            if rel == "tests/acceptance.py":
                self.assertEqual(src.count("report.write_text("), 1)
                self.assertGreaterEqual(src.count("write_result_json(report,"), 2)
                self.assertIn("report.parent.mkdir(parents=True, exist_ok=True)", src)
            else:
                self.assertTrue(".parent.mkdir(" in src, f"missing parent.mkdir in {rel}")
