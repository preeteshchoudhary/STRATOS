-- The owner assigns a stable loopback hostname to a project on one node.
-- No existing project enters the routing lifecycle until explicitly enrolled.
CREATE TABLE private_project_routes (
    tenant_id uuid NOT NULL,
    project_id uuid NOT NULL,
    node_id uuid NOT NULL REFERENCES execution_nodes(id),
    hostname text NOT NULL CHECK (
        length(hostname) <= 63 AND hostname ~ '^[a-z0-9]([a-z0-9-]*[a-z0-9])?\.stratos\.test$'
    ),
    active_deployment_id uuid,
    previous_deployment_id uuid,
    PRIMARY KEY (tenant_id, project_id),
    UNIQUE (node_id, hostname),
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects(tenant_id, id),
    FOREIGN KEY (tenant_id, project_id, active_deployment_id)
        REFERENCES deployments(tenant_id, project_id, id),
    FOREIGN KEY (tenant_id, project_id, previous_deployment_id)
        REFERENCES deployments(tenant_id, project_id, id)
);

-- Expose only this worker's routes, using the current READY head if available.
-- A queued or failed head leaves the last acknowledged release eligible.
CREATE FUNCTION read_private_route_targets(p_node uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'project', route.project_id,
        'host', route.hostname,
        'deployment', coalesce(candidate.id, active.id),
        'endpoints', coalesce(candidate.endpoints, active.endpoints)
    ) ORDER BY route.hostname), '[]'::jsonb)
    FROM private_project_routes route
    JOIN execution_nodes node ON node.id=route.node_id AND node.enabled AND node.login_name=session_user
    JOIN deployment_heads head ON head.tenant_id=route.tenant_id AND head.project_id=route.project_id
    LEFT JOIN (
        deployments candidate JOIN node_reservations candidate_slot ON candidate_slot.deployment_id=candidate.id
    ) ON candidate.id=head.deployment_id AND candidate.state='READY' AND candidate_slot.node_id=node.id
    LEFT JOIN (
        deployments active JOIN node_reservations active_slot ON active_slot.deployment_id=active.id
    ) ON active.id=route.active_deployment_id AND active.state='READY' AND active_slot.node_id=node.id
    WHERE node.id=p_node AND coalesce(candidate.id, active.id) IS NOT NULL
$$;

-- The node controller calls this after the router activates the candidate and
-- reports its predecessor drained. A changed candidate invalidates a late ack.
CREATE FUNCTION confirm_private_route(p_node uuid, p_project uuid, p_deployment uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    PERFORM 1 FROM deployment_heads head
        JOIN private_project_routes route USING (tenant_id, project_id)
        JOIN execution_nodes node ON node.id=route.node_id
        JOIN deployments candidate ON candidate.id=head.deployment_id
        JOIN node_reservations reservation ON reservation.deployment_id=candidate.id AND reservation.node_id=node.id
        WHERE route.project_id=p_project AND node.id=p_node AND node.enabled AND node.login_name=session_user
          AND candidate.id=p_deployment AND candidate.state='READY' AND candidate.endpoints IS NOT NULL
        FOR SHARE OF head, candidate, reservation, node;
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE private_project_routes
        SET previous_deployment_id=CASE WHEN active_deployment_id IS DISTINCT FROM p_deployment
                                       THEN active_deployment_id ELSE previous_deployment_id END,
            active_deployment_id=p_deployment
        WHERE project_id=p_project AND node_id=p_node;
    RETURN FOUND;
END $$;

REVOKE ALL ON FUNCTION read_private_route_targets(uuid), confirm_private_route(uuid,uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION read_private_route_targets(uuid), confirm_private_route(uuid,uuid,uuid) TO stratos_executor;

-- Preserve the previous release until the successor's route is acknowledged.
-- Failed deployments and projects with no route retain the existing cleanup path.
CREATE OR REPLACE FUNCTION claim_deployment_cleanup(p_node uuid) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    d deployments%ROWTYPE;
    token uuid := gen_random_uuid();
BEGIN
    SELECT dp.* INTO d FROM node_reservations r JOIN execution_nodes n ON n.id=r.node_id
        JOIN deployments dp ON dp.id=r.deployment_id JOIN deployment_heads h USING (tenant_id,project_id)
        JOIN deployments successor ON successor.id=h.deployment_id
        LEFT JOIN private_project_routes route ON route.tenant_id=dp.tenant_id AND route.project_id=dp.project_id
        WHERE n.id=p_node AND n.login_name=session_user
        AND (dp.state IN ('FAILED','SUPERSEDED') OR
            (dp.state='READY' AND successor.id<>dp.id AND successor.state='READY'
             AND (route.project_id IS NULL OR (route.active_deployment_id=successor.id
                 AND dp.id IS DISTINCT FROM route.previous_deployment_id))))
        AND r.cleanup_attempts<3 AND r.cleanup_after<=clock_timestamp()
        ORDER BY r.cleanup_after LIMIT 1 FOR UPDATE OF r SKIP LOCKED;
    IF NOT FOUND THEN RETURN NULL; END IF;
    UPDATE node_reservations SET cleanup_token=token,cleanup_after=now()+interval '5 minutes',
        cleanup_attempts=cleanup_attempts+1 WHERE deployment_id=d.id;
    RETURN jsonb_build_object('id',d.id,'project_id',d.project_id,'tenant_id',d.tenant_id,'token',token);
END $$;

-- Serialize with a deployment admission and require the operator's expected
-- active deployment. The existing route stays active until rollback is acked.
CREATE FUNCTION request_private_route_rollback(p_project uuid, p_expected uuid) RETURNS uuid
LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    retained uuid;
BEGIN
    SELECT route.previous_deployment_id INTO retained
        FROM deployment_heads head
        JOIN private_project_routes route USING (tenant_id, project_id)
        JOIN deployments previous ON previous.id=route.previous_deployment_id
        JOIN node_reservations slot ON slot.deployment_id=previous.id AND slot.node_id=route.node_id
        JOIN execution_nodes node ON node.id=route.node_id AND node.enabled
        WHERE head.project_id=p_project AND head.deployment_id=p_expected
          AND route.active_deployment_id=p_expected AND previous.state='READY'
          AND previous.endpoints IS NOT NULL AND slot.cleanup_token IS NULL
        FOR UPDATE OF head FOR SHARE OF route, previous, slot, node;
    IF NOT FOUND THEN RETURN NULL; END IF;
    UPDATE deployment_heads SET deployment_id=retained WHERE project_id=p_project;
    INSERT INTO deployment_events(deployment_id,state,reason)
        VALUES(retained,'READY','operator requested route rollback');
    RETURN retained;
END $$;
REVOKE ALL ON FUNCTION request_private_route_rollback(uuid,uuid) FROM PUBLIC;
