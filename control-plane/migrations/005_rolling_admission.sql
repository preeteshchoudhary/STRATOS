-- Enable a node only after its rolling executor and recovery path are qualified.
ALTER TABLE execution_nodes ADD COLUMN rolling_ready boolean NOT NULL DEFAULT false;

CREATE TABLE rolling_release_requests (
    tenant_id uuid NOT NULL,
    project_id uuid NOT NULL,
    deployment_id uuid PRIMARY KEY,
    base_deployment_id uuid NOT NULL CHECK (base_deployment_id <> deployment_id),
    node_id uuid NOT NULL REFERENCES execution_nodes(id),
    policy jsonb NOT NULL CHECK (jsonb_typeof(policy)='object'),
    FOREIGN KEY (tenant_id, project_id, deployment_id) REFERENCES deployments(tenant_id, project_id, id),
    FOREIGN KEY (tenant_id, project_id, base_deployment_id) REFERENCES deployments(tenant_id, project_id, id)
);
CREATE INDEX rolling_requests_by_project ON rolling_release_requests(tenant_id, project_id);
GRANT SELECT ON rolling_release_requests TO stratos_app;

-- Called by API admission before changing the deployment head, in the same
-- transaction as creation of the candidate and its initial job.
CREATE FUNCTION reserve_rolling_admission(
    p_tenant uuid, p_project uuid, p_candidate uuid, p_policy jsonb
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    base_id uuid;
    assigned_node uuid;
    replica_count integer;
    surge integer := (p_policy->>'max_surge')::integer;
    unavailable integer := (p_policy->>'max_unavailable')::integer;
    min_ready integer := (p_policy->>'min_ready_seconds')::integer;
    deadline integer := (p_policy->>'timeout_seconds')::integer;
    grace integer := (p_policy->>'drain_grace_seconds')::integer;
BEGIN
    SELECT base.id, node.id, base.replicas INTO base_id, assigned_node, replica_count
    FROM private_project_routes route
    JOIN deployment_heads head USING (tenant_id, project_id)
    JOIN deployments base ON base.id=head.deployment_id AND base.id=route.active_deployment_id
    JOIN node_reservations slot ON slot.deployment_id=base.id AND slot.node_id=route.node_id
    JOIN execution_nodes node ON node.id=slot.node_id
    JOIN deployments candidate ON candidate.id=p_candidate
        AND candidate.tenant_id=route.tenant_id AND candidate.project_id=route.project_id
    WHERE route.tenant_id=p_tenant AND route.project_id=p_project
      AND node.enabled AND node.rolling_ready AND base.state='READY' AND base.endpoints IS NOT NULL
      AND candidate.state='QUEUED' AND candidate.replicas=base.replicas AND slot.cleanup_token IS NULL
    FOR SHARE OF head, route, base, slot, node;
    IF NOT FOUND THEN RETURN false; END IF;
    IF (surge BETWEEN 0 AND replica_count AND unavailable BETWEEN 0 AND replica_count-1
        AND surge + unavailable > 0 AND deadline BETWEEN 10 AND 1800
        AND min_ready BETWEEN 0 AND deadline-1 AND grace BETWEEN 0 AND deadline-1)
        IS DISTINCT FROM true THEN
        RETURN false;
    END IF;
    INSERT INTO rolling_release_requests(tenant_id,project_id,deployment_id,base_deployment_id,node_id,policy)
        VALUES(p_tenant,p_project,p_candidate,base_id,assigned_node,p_policy);
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION reserve_rolling_admission(uuid,uuid,uuid,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION reserve_rolling_admission(uuid,uuid,uuid,jsonb) TO stratos_app;
