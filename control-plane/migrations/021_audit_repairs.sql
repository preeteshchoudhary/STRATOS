-- Ensure failed or superseded canary candidates never wedge future rollouts or crash-loop recovery.
CREATE FUNCTION cleanup_inactive_canary_rollout() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    DELETE FROM canary_rollouts WHERE deployment_id = NEW.id;
    RETURN NULL;
END $$;

CREATE TRIGGER canary_cleanup_on_terminal
AFTER UPDATE OF state ON deployments
FOR EACH ROW WHEN (NEW.state IN ('FAILED', 'SUPERSEDED'))
EXECUTE FUNCTION cleanup_inactive_canary_rollout();

CREATE OR REPLACE FUNCTION promote_canary_rollout(p_tenant uuid, p_project uuid, p_deployment uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    rollout canary_rollouts%ROWTYPE;
    candidate deployments%ROWTYPE;
BEGIN
    SELECT * INTO rollout FROM canary_rollouts
        WHERE tenant_id=p_tenant AND project_id=p_project AND deployment_id=p_deployment FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM 1 FROM deployment_heads
        WHERE tenant_id=p_tenant AND project_id=p_project AND deployment_id=p_deployment FOR SHARE;
    IF NOT FOUND THEN RETURN false; END IF;
    SELECT * INTO STRICT candidate FROM deployments WHERE id=p_deployment FOR UPDATE;
    IF candidate.state <> 'READY' THEN RETURN false; END IF;
    UPDATE private_project_routes SET active_deployment_id=p_deployment,
        previous_deployment_id=rollout.baseline_id
        WHERE tenant_id=p_tenant AND project_id=p_project AND active_deployment_id=rollout.baseline_id;
    IF NOT FOUND THEN RETURN false; END IF;
    DELETE FROM canary_rollouts WHERE deployment_id=p_deployment;
    INSERT INTO deployment_events(deployment_id, state, reason)
        VALUES(p_deployment, 'READY', 'operator promoted canary rollout to full traffic');
    RETURN true;
END $$;

CREATE OR REPLACE FUNCTION rollback_canary_rollout(p_tenant uuid, p_project uuid, p_deployment uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    rollout canary_rollouts%ROWTYPE;
    candidate deployments%ROWTYPE;
BEGIN
    SELECT * INTO rollout FROM canary_rollouts
        WHERE tenant_id=p_tenant AND project_id=p_project AND deployment_id=p_deployment FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    SELECT * INTO STRICT candidate FROM deployments WHERE id=p_deployment FOR UPDATE;
    IF candidate.state <> 'READY' THEN RETURN false; END IF;
    UPDATE deployment_heads SET deployment_id=rollout.baseline_id
        WHERE tenant_id=p_tenant AND project_id=p_project AND deployment_id=p_deployment;
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE deployments SET state='FAILED', updated_at=now() WHERE id=p_deployment;
    DELETE FROM canary_rollouts WHERE deployment_id=p_deployment;
    INSERT INTO deployment_events(deployment_id, state, reason)
        VALUES(p_deployment, 'FAILED', 'canary error budget exceeded; operator triggered rollback');
    RETURN true;
END $$;

-- Enforce single-line env var values so container --env-file injection never silently drops variables.
ALTER TABLE project_env_vars
    ADD CONSTRAINT project_env_vars_single_line
    CHECK (position(chr(10) in var_value) = 0 AND position(chr(13) in var_value) = 0);

-- Reject route relocation during active rolling or canary rollouts and retire orphaned READY state cleanly.
CREATE OR REPLACE FUNCTION relocate_private_project_route(p_project uuid, p_new_node uuid) RETURNS uuid
LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    route private_project_routes%ROWTYPE;
    old_node execution_nodes%ROWTYPE;
    new_node execution_nodes%ROWTYPE;
    head_id uuid;
    release deployments%ROWTYPE;
    reserved_cpu bigint;
    reserved_memory bigint;
BEGIN
    SELECT * INTO route FROM private_project_routes WHERE project_id=p_project FOR UPDATE;
    IF NOT FOUND OR route.node_id = p_new_node THEN RETURN NULL; END IF;

    IF EXISTS (SELECT 1 FROM canary_rollouts WHERE project_id=p_project) THEN
        RETURN NULL;
    END IF;
    IF EXISTS (SELECT 1 FROM rolling_release_requests r
               JOIN deployment_jobs j ON j.deployment_id=r.deployment_id AND j.stage='runtime'
               WHERE r.project_id=p_project AND j.status IN ('pending','leased')) THEN
        RETURN NULL;
    END IF;

    SELECT * INTO STRICT old_node FROM execution_nodes WHERE id=route.node_id FOR UPDATE;
    IF old_node.enabled AND NOT old_node.draining THEN
        RETURN NULL;
    END IF;

    SELECT * INTO new_node FROM execution_nodes WHERE id=p_new_node FOR UPDATE;
    IF NOT FOUND OR NOT new_node.enabled OR new_node.draining
       OR new_node.last_heartbeat_at IS NULL
       OR new_node.last_heartbeat_at <= clock_timestamp() - interval '30 seconds' THEN
        RETURN NULL;
    END IF;

    SELECT deployment_id INTO head_id FROM deployment_heads WHERE project_id=p_project FOR UPDATE;
    IF head_id IS NOT NULL THEN
        SELECT * INTO STRICT release FROM deployments WHERE id=head_id FOR UPDATE;
        IF release.image_ref IS NOT NULL AND release.state NOT IN ('FAILED','SUPERSEDED') THEN
            SELECT coalesce(sum(cpu_millis),0), coalesce(sum(memory_mib),0)
                INTO reserved_cpu, reserved_memory
                FROM node_reservations WHERE node_id=p_new_node;
            IF reserved_cpu + release.cpu_millis * release.replicas > new_node.cpu_millis
               OR reserved_memory + release.memory_mib * release.replicas > new_node.memory_mib THEN
                RETURN NULL;
            END IF;
        END IF;
    END IF;

    UPDATE deployments SET state='SUPERSEDED', endpoints=NULL, updated_at=now()
        WHERE project_id=p_project AND state='READY' AND id IS DISTINCT FROM head_id;

    DELETE FROM node_reservations r USING deployments d
        WHERE r.deployment_id=d.id AND d.project_id=p_project AND r.node_id=old_node.id;

    UPDATE private_project_routes
        SET node_id=p_new_node, active_deployment_id=NULL, previous_deployment_id=NULL
        WHERE project_id=p_project;

    IF head_id IS NOT NULL AND release.image_ref IS NOT NULL AND release.state NOT IN ('FAILED','SUPERSEDED') THEN
        UPDATE deployments SET state='IMAGE_PUBLISHED', endpoints=NULL, updated_at=now()
            WHERE id=head_id;
        INSERT INTO deployment_jobs(deployment_id, stage, status, attempts, lease_id, lease_until, created_at)
            VALUES(head_id, 'runtime', 'pending', 0, NULL, NULL, clock_timestamp())
            ON CONFLICT (deployment_id, stage) DO UPDATE
            SET status='pending', lease_id=NULL, lease_until=NULL, attempts=0, created_at=clock_timestamp();
        INSERT INTO deployment_events(deployment_id, state, reason)
            VALUES(head_id, 'IMAGE_PUBLISHED', 'owner relocated project route to replacement node');
        RETURN head_id;
    END IF;
    RETURN p_new_node;
END $$;
