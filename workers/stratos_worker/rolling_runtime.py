"""Single-node rolling transitions for a verified release and one private route."""
from pathlib import Path
import time
from uuid import UUID

from .rolling import RollingCheckpoint, execute
from .runtime import is_ready, prepare_release


class RuntimeSurface:
    def __init__(self, engine, old, candidate, route, report, fence, env_vars=None):
        self.engine = engine
        self.old = old
        self.candidate = candidate
        self.route = route
        self.fence = fence
        self.env_vars = env_vars
        self.network, self.digest, self.image, self.port = prepare_release(engine, candidate, report)

    def ready(self, endpoint):
        return is_ready(endpoint)

    def start(self, index):
        if self.fence is not None:
            self.fence()
        return self.engine.workload(self.candidate, index, self.network, self.digest,
                                    self.image, self.port, env_vars=self.env_vars)

    def publish(self, endpoints):
        if self.fence is not None:
            self.fence()
        return self.route.publish(endpoints)

    def acknowledged(self, publication):
        return self.route.acknowledged(publication)

    def stop(self, replica):
        if self.fence is not None:
            self.fence()
        self.engine.stop_replica(self.old, int(replica))


def replace_release(engine, old, candidate, endpoints, route, policy, report, *, checkpoint_path=None, fence=None, env_vars=None):
    """Run one owning controller for a single private route."""
    if (UUID(old["id"]) == UUID(candidate["id"])
            or any(UUID(old[key]) != UUID(candidate[key]) for key in ("tenant_id", "project_id"))
            or candidate["replicas"] != policy.desired
            or old["replicas"] != policy.desired
            or len(endpoints) != policy.desired):
        raise ValueError("rolling replacement requires two compatible releases of one project")
    surface = RuntimeSurface(engine, old, candidate, route, report, fence, env_vars=env_vars)
    report("VERIFYING", "rolling replacement applying readiness and drain checks")
    old_endpoints = {str(index): endpoint for index, endpoint in enumerate(endpoints)}
    checkpoint = None
    if checkpoint_path is not None:
        scope = [{"id": job["id"], "image": job["image_ref"],
                  "tenant": job["tenant_id"], "project": job["project_id"],
                  "cpu_millis": job["cpu_millis"], "memory_mib": job["memory_mib"]}
                 for job in (old, candidate)]
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        checkpoint = RollingCheckpoint(checkpoint_path, scope, boot)
    return execute(policy, surface, old_endpoints, monotonic=time.monotonic,
                   wait=time.sleep, checkpoint=checkpoint)
