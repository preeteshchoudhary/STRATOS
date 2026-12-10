# Private routing acceptance

The routing acceptance uses the dedicated Multipass node and its existing
private control plane. It stages current sources, applies pending migrations
through the operator container, creates a new acceptance project, and deploys
two revisions of the reviewed sample through the API. Each revision uses the
same reviewed commit and runs in distinct containers. A temporary loopback
router runs as a separate account and reads snapshots from the enrolled
runtime worker. The run checks both replica identities before and after a
blue-green cutover and an operator rollback. It samples HTTP traffic during
the cutover and rollback.

From the Mac checkout, run:

```sh
bash scripts/run-private-api-acceptance.sh --routing
```

Supply the GitHub App client ID and the local PEM path when prompted. The
script renews the read-only source credential and prints the Mac log path.
On success it reports `PASS controller routed live traffic through blue-green
cutover and operator rollback`. The temporary router and worker units stop on
exit. The acceptance project and its releases remain available for inspection.

## Rolling runtime acceptance

Run the dedicated VM check against a known READY deployment with at least two
replicas. It creates two temporary releases from the signed image already
recorded for the source deployment, with independent replica identities and a
temporary private route. A surge of one and zero allowed unavailable replicas
apply to the test. The check sends HTTP traffic during replacement, verifies
the mixed route, and checks that old containers are stopped and both new
replicas are serving by completion.

```sh
bash scripts/check-rolling-runtime.sh READY_DEPLOYMENT_UUID
```

The test uses the dedicated router account and group provisioned by blue-green
acceptance. It removes the temporary releases after stopping the test router.
No GitHub credential is needed. Durable rolling admission and restart recovery
are separate from this runtime acceptance.

Append `--restart` to verify runtime process restart. The first runtime process
exits after the mixed route is acknowledged and before the corresponding old
replica stops. A second process resumes from the same checkpoint. The router
stays up and an independent client samples the private route across the process
boundary.

## Rolling API acceptance

Run `bash scripts/run-private-api-acceptance.sh --rolling-api` from the Mac.
Supply the GitHub App client ID and local PEM path at the prompts. The run starts
a temporary API on VM loopback and creates a fresh acceptance project. It checks
the API policy, the worker's recorded peak of three replicas for a two-replica
release, the base deployment's retirement and sampled HTTP availability during
replacement. The temporary API, workers and router stop on exit. The existing
control-plane API remains on its original loopback port.

The runner verifies two fresh capacity reports from the enrolled runtime
before submitting the deployment. Look for `PASS live runtime node registered
capacity and refreshed its heartbeat` in the Mac evidence log.
