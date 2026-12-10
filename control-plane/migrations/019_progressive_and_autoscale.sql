ALTER TABLE canary_rollouts ADD COLUMN paused boolean NOT NULL DEFAULT false;

CREATE OR REPLACE FUNCTION read_canary_rollouts(p_node uuid) RETURNS jsonb
LANGUAGE sql SECURITY DEFINER STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT coalesce(jsonb_agg(jsonb_build_object(
   'deployment',c.deployment_id,'project',c.project_id,'hostname',r.hostname,
   'stage',c.stage,'weights',c.weights,'publication',c.publication,'paused',c.paused,
   'sample_size',c.sample_size,'max_error_rate',c.max_error_rate,
   'candidate_endpoints',candidate.endpoints,'baseline_endpoints',baseline.endpoints
 ) ORDER BY r.hostname),'[]'::jsonb)
 FROM canary_rollouts c
 JOIN private_project_routes r ON r.project_id=c.project_id AND r.tenant_id=c.tenant_id AND r.node_id=p_node
 JOIN execution_nodes n ON n.id=p_node AND n.login_name=session_user AND n.enabled
 JOIN deployments candidate ON candidate.id=c.deployment_id AND candidate.state='READY'
 JOIN deployments baseline ON baseline.id=c.baseline_id AND baseline.state='READY'
 WHERE EXISTS(SELECT 1 FROM deployment_heads h WHERE h.deployment_id=c.deployment_id)
$$;

CREATE OR REPLACE FUNCTION analyze_canary(p_deployment uuid, p_stage smallint,
 p_candidate_requests bigint, p_candidate_errors bigint,
 p_baseline_requests bigint, p_baseline_errors bigint)
RETURNS text LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    rollout canary_rollouts%ROWTYPE;
    candidate deployments%ROWTYPE;
    next_weights smallint[];
BEGIN
    SELECT * INTO rollout FROM canary_rollouts WHERE deployment_id=p_deployment FOR UPDATE;
    IF NOT FOUND OR
       (p_candidate_requests>=0 AND p_candidate_errors BETWEEN 0 AND p_candidate_requests
        AND p_baseline_requests>=0 AND p_baseline_errors BETWEEN 0 AND p_baseline_requests) IS NOT TRUE
    THEN RETURN 'invalid'; END IF;
    IF rollout.paused THEN RETURN 'paused'; END IF;
    IF p_stage IS DISTINCT FROM rollout.stage THEN RETURN 'stale'; END IF;
    SELECT * INTO STRICT candidate FROM deployments WHERE id=p_deployment FOR UPDATE;
    IF candidate.state<>'READY' OR NOT EXISTS(
       SELECT 1 FROM deployment_heads WHERE deployment_id=p_deployment) THEN RETURN 'stale'; END IF;
    IF p_candidate_requests<rollout.sample_size OR p_baseline_requests<rollout.sample_size THEN RETURN 'waiting'; END IF;

    IF p_candidate_errors::numeric / greatest(p_candidate_requests,1)>rollout.max_error_rate
       OR p_candidate_errors::numeric / greatest(p_candidate_requests,1)>
          p_baseline_errors::numeric / greatest(p_baseline_requests,1)+rollout.max_error_rate THEN
        UPDATE deployment_heads SET deployment_id=rollout.baseline_id WHERE project_id=rollout.project_id
          AND tenant_id=rollout.tenant_id AND deployment_id=p_deployment;
        IF NOT FOUND THEN RETURN 'stale'; END IF;
        UPDATE deployments SET state='FAILED',updated_at=now() WHERE id=p_deployment;
        DELETE FROM canary_rollouts WHERE deployment_id=p_deployment;
        INSERT INTO deployment_events(deployment_id,state,reason)
          VALUES(p_deployment,'FAILED','canary error budget exceeded; baseline restored');
        RETURN 'rollback';
    END IF;

    next_weights := CASE rollout.stage
      WHEN 1 THEN ARRAY[75,25]::smallint[]
      WHEN 2 THEN ARRAY[50,50]::smallint[]
      WHEN 3 THEN ARRAY[10,90]::smallint[]
      ELSE NULL END;
    IF next_weights IS NULL THEN
      UPDATE private_project_routes SET active_deployment_id=p_deployment,
        previous_deployment_id=rollout.baseline_id WHERE project_id=rollout.project_id
        AND tenant_id=rollout.tenant_id AND active_deployment_id=rollout.baseline_id;
      IF NOT FOUND THEN RETURN 'stale'; END IF;
      DELETE FROM canary_rollouts WHERE deployment_id=p_deployment;
      INSERT INTO deployment_events(deployment_id,state,reason)
        VALUES(p_deployment,'READY','canary analysis promoted candidate to full traffic');
      RETURN 'promoted';
    END IF;
    UPDATE canary_rollouts SET stage=stage+1,weights=next_weights,stage_started_at=clock_timestamp()
      WHERE deployment_id=p_deployment;
    INSERT INTO deployment_events(deployment_id,state,reason)
      VALUES(p_deployment,'READY',format('canary passed stage %s; traffic is %s/%s',rollout.stage,next_weights[1],next_weights[2]));
    RETURN 'advance';
END $$;

CREATE FUNCTION set_canary_paused(p_tenant uuid, p_project uuid, p_deployment uuid, p_paused boolean)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    UPDATE canary_rollouts SET paused=p_paused
        WHERE tenant_id=p_tenant AND project_id=p_project AND deployment_id=p_deployment;
    IF NOT FOUND THEN RETURN false; END IF;
    INSERT INTO deployment_events(deployment_id, state, reason)
        SELECT d.id, d.state, CASE WHEN p_paused THEN 'operator paused canary rollout' ELSE 'operator resumed canary rollout' END
        FROM deployments d WHERE d.id=p_deployment;
    RETURN true;
END $$;

CREATE FUNCTION promote_canary_rollout(p_tenant uuid, p_project uuid, p_deployment uuid)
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
    UPDATE private_project_routes SET active_deployment_id=p_deployment,
        previous_deployment_id=rollout.baseline_id
        WHERE tenant_id=p_tenant AND project_id=p_project AND active_deployment_id=rollout.baseline_id;
    IF NOT FOUND THEN RETURN false; END IF;
    DELETE FROM canary_rollouts WHERE deployment_id=p_deployment;
    INSERT INTO deployment_events(deployment_id, state, reason)
        VALUES(p_deployment, 'READY', 'operator promoted canary rollout to full traffic');
    RETURN true;
END $$;

CREATE FUNCTION rollback_canary_rollout(p_tenant uuid, p_project uuid, p_deployment uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    rollout canary_rollouts%ROWTYPE;
BEGIN
    SELECT * INTO rollout FROM canary_rollouts
        WHERE tenant_id=p_tenant AND project_id=p_project AND deployment_id=p_deployment FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE deployment_heads SET deployment_id=rollout.baseline_id
        WHERE tenant_id=p_tenant AND project_id=p_project AND deployment_id=p_deployment;
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE deployments SET state='FAILED', updated_at=now() WHERE id=p_deployment;
    DELETE FROM canary_rollouts WHERE deployment_id=p_deployment;
    INSERT INTO deployment_events(deployment_id, state, reason)
        VALUES(p_deployment, 'FAILED', 'canary error budget exceeded; operator triggered rollback');
    RETURN true;
END $$;

CREATE FUNCTION request_tenant_route_rollback(p_tenant uuid, p_project uuid, p_expected uuid)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM projects WHERE tenant_id=p_tenant AND id=p_project) THEN
        RETURN NULL;
    END IF;
    RETURN request_private_route_rollback(p_project, p_expected);
END $$;

CREATE TABLE autoscale_policies (
    project_id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    enabled boolean NOT NULL DEFAULT false,
    mode text NOT NULL DEFAULT 'reactive' CHECK (mode IN ('reactive','predictive')),
    min_replicas integer NOT NULL DEFAULT 1 CHECK (min_replicas BETWEEN 1 AND 20),
    max_replicas integer NOT NULL DEFAULT 5 CHECK (max_replicas BETWEEN min_replicas AND 20),
    target_rps double precision NOT NULL DEFAULT 50 CHECK (target_rps > 0),
    target_p95_ms double precision NOT NULL DEFAULT 100 CHECK (target_p95_ms > 0),
    cooldown_seconds integer NOT NULL DEFAULT 30 CHECK (cooldown_seconds BETWEEN 0 AND 3600),
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects(tenant_id, id)
);

CREATE TABLE autoscale_decisions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id uuid NOT NULL,
    project_id uuid NOT NULL,
    mode text NOT NULL CHECK (mode IN ('reactive','predictive')),
    previous_replicas integer NOT NULL,
    target_replicas integer NOT NULL,
    observed_rps double precision NOT NULL,
    predicted_rps double precision NOT NULL,
    p95_latency_ms double precision NOT NULL,
    reason text NOT NULL CHECK (length(reason) BETWEEN 1 AND 256),
    decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects(tenant_id, id)
);
CREATE INDEX autoscale_decisions_by_project ON autoscale_decisions(tenant_id, project_id, decided_at DESC);

CREATE TABLE slo_error_budgets (
    project_id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    target_availability double precision NOT NULL DEFAULT 0.99 CHECK (target_availability > 0 AND target_availability < 1),
    total_requests bigint NOT NULL DEFAULT 0 CHECK (total_requests >= 0),
    failed_requests bigint NOT NULL DEFAULT 0 CHECK (failed_requests >= 0 AND failed_requests <= total_requests),
    budget_remaining_ratio double precision NOT NULL DEFAULT 1.0,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects(tenant_id, id)
);

REVOKE ALL ON FUNCTION set_canary_paused(uuid,uuid,uuid,boolean),
    promote_canary_rollout(uuid,uuid,uuid),
    rollback_canary_rollout(uuid,uuid,uuid),
    request_tenant_route_rollback(uuid,uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION set_canary_paused(uuid,uuid,uuid,boolean),
    promote_canary_rollout(uuid,uuid,uuid),
    rollback_canary_rollout(uuid,uuid,uuid),
    request_tenant_route_rollback(uuid,uuid,uuid) TO stratos_app;
GRANT SELECT, INSERT, UPDATE ON autoscale_policies, slo_error_budgets TO stratos_app;
GRANT SELECT, INSERT ON autoscale_decisions TO stratos_app;
