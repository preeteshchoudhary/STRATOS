-- Ordinary route reconciliation keeps the acknowledged baseline during canary evaluation.
-- A canary-aware controller must publish weighted routes separately.
CREATE OR REPLACE FUNCTION read_private_route_targets(p_node uuid) RETURNS jsonb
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
        AND NOT EXISTS (SELECT 1 FROM canary_rollouts rollout WHERE rollout.deployment_id=candidate.id)
    LEFT JOIN (
        deployments active JOIN node_reservations active_slot ON active_slot.deployment_id=active.id
    ) ON active.id=route.active_deployment_id AND active.state='READY' AND active_slot.node_id=node.id
    WHERE node.id=p_node AND coalesce(candidate.id, active.id) IS NOT NULL
$$;

-- The node controller calls this after the router activates the candidate and
-- reports its predecessor drained. A changed candidate invalidates a late ack.
CREATE OR REPLACE FUNCTION confirm_private_route(p_node uuid, p_project uuid, p_deployment uuid) RETURNS boolean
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
    -- Serialize with begin_canary, which locks this route before inserting its policy.
    PERFORM 1 FROM private_project_routes WHERE project_id=p_project AND node_id=p_node FOR UPDATE;
    IF NOT FOUND OR EXISTS (SELECT 1 FROM canary_rollouts WHERE deployment_id=p_deployment)
    THEN RETURN false; END IF;
    UPDATE private_project_routes
        SET previous_deployment_id=CASE WHEN active_deployment_id IS DISTINCT FROM p_deployment
                                       THEN active_deployment_id ELSE previous_deployment_id END,
            active_deployment_id=p_deployment
        WHERE project_id=p_project AND node_id=p_node;
    RETURN FOUND;
END $$;
