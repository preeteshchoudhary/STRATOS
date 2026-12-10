-- Rank only currently eligible nodes for new unrouted work. Existing
-- reservations and node-local routes remain bound to their owning node.
CREATE FUNCTION preferred_execution_node(p_cpu integer,p_memory integer) RETURNS uuid
LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
    WITH candidates AS (
        SELECT n.id,n.cpu_millis,n.memory_mib,
            coalesce(reserved.cpu_millis,0) + p_cpu AS placed_cpu,
            coalesce(reserved.memory_mib,0) + p_memory AS placed_memory
        FROM execution_nodes n
        LEFT JOIN LATERAL (
            SELECT sum(r.cpu_millis) AS cpu_millis,sum(r.memory_mib) AS memory_mib
            FROM node_reservations r WHERE r.node_id=n.id
        ) reserved ON true
        WHERE n.enabled AND NOT n.draining
          AND n.last_heartbeat_at > statement_timestamp()-interval '30 seconds'
          AND n.observed_cpu_millis >= n.cpu_millis
          AND n.observed_memory_mib >= n.memory_mib
    )
    SELECT id FROM candidates
    WHERE placed_cpu<=cpu_millis AND placed_memory<=memory_mib
    ORDER BY greatest(placed_cpu::numeric/cpu_millis,placed_memory::numeric/memory_mib),
        id
    LIMIT 1
$$;

REVOKE ALL ON FUNCTION preferred_execution_node(integer,integer) FROM PUBLIC;

-- Give the preferred node time to poll. Another eligible node can claim older
-- work if that node is busy. The original node and job locks still arbitrate
-- each reservation, including when multiple workers poll at the same time.
CREATE OR REPLACE FUNCTION claim_deployment_job_for_strategy(p_stage text,p_node uuid,p_cpu integer,p_memory integer,p_rolling boolean)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog,public,pg_temp AS $$
DECLARE
    j deployment_jobs%ROWTYPE;
    d deployments%ROWTYPE;
    n execution_nodes%ROWTYPE;
    reserved_cpu bigint;
    reserved_memory bigint;
    token uuid;
    budget tenant_budgets%ROWTYPE;
    used_cpu bigint;
    used_memory bigint;
    rolling_details jsonb;
BEGIN
    IF p_rolling AND p_stage <> 'runtime' THEN
        RAISE EXCEPTION 'rolling strategy requires a runtime lease';
    END IF;
    IF p_stage='runtime' AND pg_has_role(session_user,'stratos_executor','MEMBER') THEN
        SELECT * INTO STRICT n FROM execution_nodes WHERE id=p_node AND login_name=session_user AND enabled FOR UPDATE;
        IF p_cpu IS NULL OR p_memory IS NULL OR p_cpu<n.cpu_millis OR p_memory<n.memory_mib THEN
            RAISE EXCEPTION 'configured node capacity exceeds observed capacity';
        END IF;
        IF n.last_heartbeat_at IS NULL OR n.last_heartbeat_at <= clock_timestamp()-interval '30 seconds' THEN
            RETURN NULL;
        END IF;
        SELECT COALESCE(sum(cpu_millis),0),COALESCE(sum(memory_mib),0)
            INTO reserved_cpu,reserved_memory FROM node_reservations WHERE node_id=n.id;
    ELSIF p_stage <> 'build' OR NOT pg_has_role(session_user,'stratos_builder','MEMBER') THEN
        RAISE EXCEPTION 'unauthorized worker stage';
    END IF;
    SELECT q.* INTO j FROM deployment_jobs q JOIN deployments dp ON dp.id=q.deployment_id
        LEFT JOIN node_reservations r ON r.deployment_id=dp.id
        LEFT JOIN rolling_release_requests rolling ON rolling.deployment_id=dp.id
        LEFT JOIN private_project_routes route ON route.project_id=dp.project_id
        WHERE q.stage=p_stage AND (q.status='pending' OR (q.status='leased' AND q.lease_until<clock_timestamp()))
        AND (p_stage='build'
             OR (NOT p_rolling AND rolling.deployment_id IS NULL)
             OR (p_rolling AND n.rolling_ready AND rolling.node_id=n.id AND q.attempts<3))
        AND (p_stage='build' OR r.node_id=n.id OR
             (r.node_id IS NULL AND NOT n.draining AND (route.node_id IS NULL OR route.node_id=n.id)
              AND reserved_cpu+dp.cpu_millis*dp.replicas<=n.cpu_millis
              AND reserved_memory+dp.memory_mib*dp.replicas<=n.memory_mib
              AND (route.node_id IS NOT NULL
                   OR q.created_at <= clock_timestamp()-interval '5 seconds'
                   OR n.id=preferred_execution_node(dp.cpu_millis*dp.replicas,dp.memory_mib*dp.replicas))))
        ORDER BY q.created_at,q.deployment_id LIMIT 1 FOR UPDATE OF q SKIP LOCKED;
    IF NOT FOUND THEN RETURN NULL; END IF;
    SELECT * INTO STRICT d FROM deployments WHERE id=j.deployment_id FOR UPDATE;
    IF NOT EXISTS(SELECT 1 FROM deployment_heads WHERE deployment_id=d.id) OR j.attempts>=3 THEN
        IF j.attempts>=3 THEN d.state := 'FAILED'; ELSE d.state := 'SUPERSEDED'; END IF;
        UPDATE deployment_jobs SET status='dead',lease_id=NULL,lease_until=NULL WHERE deployment_id=d.id AND stage=p_stage;
        UPDATE deployments SET state=d.state,updated_at=now() WHERE id=d.id;
        INSERT INTO deployment_events(deployment_id,state,reason) VALUES(d.id,d.state,'claim retired after supersession or retry exhaustion');
        RETURN NULL;
    END IF;
    IF p_rolling THEN
        SELECT jsonb_build_object(
            'hostname', route.hostname,
            'policy', rolling.policy,
            'base', jsonb_build_object(
                'id', base.id, 'tenant_id', base.tenant_id, 'project_id', base.project_id,
                'replicas', base.replicas, 'cpu_millis', base.cpu_millis, 'memory_mib', base.memory_mib,
                'image_ref', base.image_ref, 'endpoints', base.endpoints)
        ) INTO rolling_details
        FROM rolling_release_requests rolling
        JOIN deployments base ON base.id=rolling.base_deployment_id
        JOIN node_reservations base_slot ON base_slot.deployment_id=base.id
        JOIN private_project_routes route ON route.project_id=base.project_id
        WHERE rolling.deployment_id=d.id AND rolling.node_id=n.id
          AND base_slot.node_id=n.id AND base_slot.cleanup_token IS NULL
          AND route.node_id=n.id AND route.active_deployment_id=base.id
          AND base.state='READY' AND base.image_ref IS NOT NULL AND base.endpoints IS NOT NULL
        FOR SHARE OF base, base_slot, route;
        IF NOT FOUND THEN RETURN NULL; END IF;
    END IF;
    IF p_stage='runtime' THEN
        IF NOT EXISTS(SELECT 1 FROM node_reservations WHERE deployment_id=d.id) THEN
            SELECT * INTO STRICT budget FROM tenant_budgets WHERE tenant_id=d.tenant_id FOR UPDATE;
            SELECT coalesce(sum(r.cpu_millis),0),coalesce(sum(r.memory_mib),0) INTO used_cpu,used_memory
                FROM node_reservations r JOIN deployments dp ON dp.id=r.deployment_id WHERE dp.tenant_id=d.tenant_id;
            IF used_cpu+d.cpu_millis*d.replicas>budget.max_cpu_millis OR used_memory+d.memory_mib*d.replicas>budget.max_memory_mib THEN
                UPDATE deployment_jobs SET status='dead',lease_id=NULL,lease_until=NULL WHERE deployment_id=d.id AND stage=p_stage;
                UPDATE deployments SET state='FAILED',updated_at=now() WHERE id=d.id;
                INSERT INTO deployment_events(deployment_id,state,reason) VALUES(d.id,'FAILED','tenant resource quota exceeded');
                RETURN NULL;
            END IF;
        END IF;
        INSERT INTO node_reservations(deployment_id,node_id,cpu_millis,memory_mib) VALUES(d.id,n.id,d.cpu_millis*d.replicas,d.memory_mib*d.replicas)
            ON CONFLICT(deployment_id) DO NOTHING;
        d.state := 'SCHEDULING';
    ELSE
        d.state := 'FETCHING_SOURCE';
    END IF;
    token := gen_random_uuid();
    UPDATE deployment_jobs SET status='leased',lease_id=token,lease_until=clock_timestamp()+interval '90 seconds',
        attempts=attempts+1 WHERE deployment_id=d.id AND stage=p_stage;
    UPDATE deployments SET state=d.state,updated_at=now() WHERE id=d.id;
    INSERT INTO deployment_events(deployment_id,state,reason) VALUES(d.id,d.state,'worker acquired durable lease');
    RETURN jsonb_build_object('id',d.id,'tenant_id',d.tenant_id,'project_id',d.project_id,'repository',d.repository,
        'commit_sha',d.commit_sha,'replicas',d.replicas,'cpu_millis',d.cpu_millis,'memory_mib',d.memory_mib,
        'image_ref',d.image_ref,'lease',token,'stage',p_stage)
        || CASE WHEN p_rolling THEN jsonb_build_object('rolling', rolling_details) ELSE '{}'::jsonb END;
END $$;
