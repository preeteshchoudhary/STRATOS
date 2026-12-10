-- A rolling reservation pins the published mixed snapshot while a replacement
-- is awaiting a fresh lease or manual recovery after retry exhaustion.
CREATE FUNCTION rolling_snapshot_held(p_node uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
    SELECT EXISTS (
        SELECT 1 FROM rolling_release_requests rolling
        JOIN execution_nodes node ON node.id=rolling.node_id AND node.login_name=session_user
        JOIN node_reservations slot ON slot.deployment_id=rolling.deployment_id AND slot.node_id=node.id
        JOIN deployment_jobs job ON job.deployment_id=slot.deployment_id AND job.stage='runtime'
        WHERE node.id=p_node AND job.status='leased'
    )
$$;

CREATE FUNCTION finish_rolling_deployment(p_id uuid,p_lease uuid,p_endpoints jsonb) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    rollout rolling_release_requests%ROWTYPE;
BEGIN
    SELECT rolling.* INTO rollout FROM rolling_release_requests rolling
        JOIN execution_nodes node ON node.id=rolling.node_id AND node.login_name=session_user
        WHERE rolling.deployment_id=p_id;
    IF NOT FOUND THEN RETURN false; END IF;
    IF NOT record_deployment_step(p_id,'runtime',p_lease,'READY',
            'rolling replacement and route drains completed',jsonb_build_object('endpoints',p_endpoints)) THEN
        RETURN false;
    END IF;
    UPDATE private_project_routes SET active_deployment_id=p_id,
        previous_deployment_id=CASE WHEN previous_deployment_id=rollout.base_deployment_id
                                    THEN NULL ELSE previous_deployment_id END
        WHERE tenant_id=rollout.tenant_id AND project_id=rollout.project_id AND node_id=rollout.node_id
          AND active_deployment_id=rollout.base_deployment_id;
    IF NOT FOUND THEN RAISE EXCEPTION 'rolling route changed before completion'; END IF;
    UPDATE deployments SET state='SUPERSEDED',endpoints=NULL,updated_at=now()
        WHERE id=rollout.base_deployment_id AND state='READY';
    IF NOT FOUND THEN RAISE EXCEPTION 'rolling base changed before completion'; END IF;
    INSERT INTO deployment_events(deployment_id,state,reason)
        VALUES(rollout.base_deployment_id,'SUPERSEDED','rolling replacement drained and stopped all base replicas');
    RETURN true;
END $$;

REVOKE ALL ON FUNCTION rolling_snapshot_held(uuid), finish_rolling_deployment(uuid,uuid,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION rolling_snapshot_held(uuid), finish_rolling_deployment(uuid,uuid,jsonb) TO stratos_executor;
