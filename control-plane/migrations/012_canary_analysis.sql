CREATE TABLE canary_rollouts (
    deployment_id uuid PRIMARY KEY REFERENCES deployments(id),
    tenant_id uuid NOT NULL,
    project_id uuid NOT NULL,
    baseline_id uuid NOT NULL,
    stage smallint NOT NULL DEFAULT 1 CHECK(stage BETWEEN 1 AND 4),
    stage_started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    weights smallint[] NOT NULL DEFAULT ARRAY[90,10]::smallint[],
    sample_size integer NOT NULL DEFAULT 20 CHECK(sample_size BETWEEN 1 AND 10000),
    max_error_rate numeric(5,4) NOT NULL DEFAULT 0.0500 CHECK(max_error_rate BETWEEN 0 AND 1),
    FOREIGN KEY(tenant_id,project_id,baseline_id) REFERENCES deployments(tenant_id,project_id,id),
    FOREIGN KEY(tenant_id,project_id,deployment_id) REFERENCES deployments(tenant_id,project_id,id),
    CHECK((array_ndims(weights)=1 AND array_lower(weights,1)=1 AND cardinality(weights)=2
           AND weights[1]+weights[2]=100 AND weights[1]>0 AND weights[2]>0) IS TRUE)
);

-- Call during API admission, before the build job can be claimed. The
-- baseline is captured and locked with the route in the enqueue transaction.
CREATE FUNCTION reserve_canary_admission(p_tenant uuid,p_project uuid,p_candidate uuid,
 p_weights smallint[],p_sample integer,p_error numeric) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE baseline uuid;
BEGIN
    IF (array_ndims(p_weights)=1 AND array_lower(p_weights,1)=1 AND cardinality(p_weights)=2
        AND p_weights[1]+p_weights[2]=100 AND p_weights[1]>0 AND p_weights[2]>0
        AND p_sample BETWEEN 1 AND 10000 AND p_error BETWEEN 0 AND 1) IS NOT TRUE THEN RETURN false; END IF;
    SELECT active_deployment_id INTO baseline FROM private_project_routes
      WHERE tenant_id=p_tenant AND project_id=p_project FOR UPDATE;
    IF baseline IS NULL OR NOT EXISTS(SELECT 1 FROM deployments
      WHERE id=baseline AND tenant_id=p_tenant AND project_id=p_project
      AND state='READY' AND endpoints IS NOT NULL)
      OR EXISTS(SELECT 1 FROM canary_rollouts WHERE project_id=p_project) THEN RETURN false; END IF;
    INSERT INTO canary_rollouts(deployment_id,tenant_id,project_id,baseline_id,weights,sample_size,max_error_rate)
      VALUES(p_candidate,p_tenant,p_project,baseline,p_weights,p_sample,p_error);
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION reserve_canary_admission(uuid,uuid,uuid,smallint[],integer,numeric) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION reserve_canary_admission(uuid,uuid,uuid,smallint[],integer,numeric) TO stratos_app;

CREATE FUNCTION begin_canary(p_deployment uuid, p_weights smallint[], p_sample integer, p_error numeric)
RETURNS boolean LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    candidate deployments%ROWTYPE;
    baseline uuid;
BEGIN
    SELECT * INTO candidate FROM deployments WHERE id=p_deployment FOR UPDATE;
    IF NOT FOUND OR candidate.state<>'READY' OR candidate.endpoints IS NULL THEN RETURN false; END IF;
    SELECT active_deployment_id INTO baseline FROM private_project_routes
      WHERE project_id=candidate.project_id AND tenant_id=candidate.tenant_id FOR UPDATE;
    IF baseline IS NULL OR baseline=p_deployment OR
       (array_ndims(p_weights)=1 AND array_lower(p_weights,1)=1 AND cardinality(p_weights)=2
        AND p_weights[1]+p_weights[2]=100 AND p_weights[1]>0 AND p_weights[2]>0
        AND p_sample BETWEEN 1 AND 10000 AND p_error BETWEEN 0 AND 1) IS NOT TRUE
    THEN RETURN false; END IF;
    IF NOT EXISTS(SELECT 1 FROM deployments WHERE id=baseline AND state='READY' AND endpoints IS NOT NULL)
       OR NOT EXISTS(SELECT 1 FROM node_reservations WHERE deployment_id=p_deployment)
       OR NOT EXISTS(SELECT 1 FROM node_reservations WHERE deployment_id=baseline) THEN RETURN false; END IF;
    INSERT INTO canary_rollouts(deployment_id,tenant_id,project_id,baseline_id,weights,sample_size,max_error_rate)
      VALUES(p_deployment,candidate.tenant_id,candidate.project_id,baseline,p_weights,p_sample,p_error)
      ON CONFLICT(deployment_id) DO NOTHING;
    RETURN FOUND;
END $$;

CREATE FUNCTION analyze_canary(p_deployment uuid, p_stage smallint,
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

REVOKE ALL ON FUNCTION begin_canary(uuid,smallint[],integer,numeric),
 analyze_canary(uuid,smallint,bigint,bigint,bigint,bigint) FROM PUBLIC;
GRANT SELECT ON canary_rollouts TO stratos_app;
