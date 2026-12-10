ALTER TABLE deployment_incidents
    ADD COLUMN resolved_by uuid REFERENCES users(id);

-- Allow an authorized editor to resolve an open project incident once.
CREATE FUNCTION resolve_deployment_incident(
    p_tenant uuid, p_project uuid, p_incident uuid, p_actor uuid
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    UPDATE deployment_incidents
        SET status='resolved',
            resolved_at=coalesce(resolved_at, clock_timestamp()),
            resolved_by=coalesce(resolved_by, p_actor)
        WHERE id=p_incident AND tenant_id=p_tenant AND project_id=p_project;
    RETURN FOUND;
END $$;

-- Refresh one replica's loopback port if restarting its ingress relay reassigned
-- its ephemeral host port.
CREATE FUNCTION update_replica_endpoint(
    p_node uuid, p_deployment uuid, p_index integer, p_port integer
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    current deployments%ROWTYPE;
BEGIN
    IF p_index IS NULL OR p_index < 0 OR p_index > 19 OR p_port IS NULL OR p_port < 1 OR p_port > 65535 THEN
        RAISE EXCEPTION 'invalid replica endpoint update';
    END IF;
    IF NOT (pg_has_role(session_user,'stratos_executor','MEMBER') AND EXISTS(
        SELECT 1 FROM execution_nodes
        WHERE id=p_node AND login_name=session_user AND enabled)) THEN
        RAISE EXCEPTION 'unauthorized worker';
    END IF;
    SELECT d.* INTO current FROM deployments d
        JOIN node_reservations r ON r.deployment_id=d.id AND r.node_id=p_node AND r.cleanup_token IS NULL
        WHERE d.id=p_deployment AND d.state='READY'
          AND jsonb_typeof(d.endpoints)='array' AND p_index < jsonb_array_length(d.endpoints)
        FOR UPDATE OF d;
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE deployments
        SET endpoints=jsonb_set(endpoints, ARRAY[p_index::text, 'port'], to_jsonb(p_port)),
            updated_at=now()
        WHERE id=p_deployment;
    RETURN true;
END $$;

REVOKE ALL ON FUNCTION resolve_deployment_incident(uuid,uuid,uuid,uuid),
    update_replica_endpoint(uuid,uuid,integer,integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION resolve_deployment_incident(uuid,uuid,uuid,uuid) TO stratos_app;
GRANT EXECUTE ON FUNCTION update_replica_endpoint(uuid,uuid,integer,integer) TO stratos_executor;
