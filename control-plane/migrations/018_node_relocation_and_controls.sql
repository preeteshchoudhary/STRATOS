-- Read-only node capacity and health summary without exposing worker login names.
CREATE FUNCTION list_execution_nodes_summary() RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'id', n.id,
        'cpu_millis', n.cpu_millis,
        'memory_mib', n.memory_mib,
        'observed_cpu_millis', n.observed_cpu_millis,
        'observed_memory_mib', n.observed_memory_mib,
        'reserved_cpu_millis', coalesce(r.cpu_millis, 0),
        'reserved_memory_mib', coalesce(r.memory_mib, 0),
        'enabled', n.enabled,
        'draining', n.draining,
        'rolling_ready', n.rolling_ready,
        'last_heartbeat_at', n.last_heartbeat_at,
        'heartbeat_fresh', (n.last_heartbeat_at IS NOT NULL AND n.last_heartbeat_at > clock_timestamp() - interval '30 seconds')
    ) ORDER BY n.id), '[]'::jsonb)
    FROM execution_nodes n
    LEFT JOIN LATERAL (
        SELECT sum(cpu_millis) AS cpu_millis, sum(memory_mib) AS memory_mib
        FROM node_reservations WHERE node_id=n.id
    ) r ON true
$$;

-- Tenant-scoped project route, placement node, and active/retained replica topology.
CREATE FUNCTION read_project_topology(p_tenant uuid, p_project uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
    SELECT jsonb_build_object(
        'project_id', p.id,
        'hostname', route.hostname,
        'node_id', route.node_id,
        'active_deployment_id', route.active_deployment_id,
        'previous_deployment_id', route.previous_deployment_id,
        'head_deployment_id', head.deployment_id,
        'head_state', head_dep.state,
        'active_endpoints', coalesce(active_dep.endpoints, '[]'::jsonb),
        'head_endpoints', coalesce(head_dep.endpoints, '[]'::jsonb),
        'reserved_node_id', res.node_id
    )
    FROM projects p
    LEFT JOIN private_project_routes route ON route.tenant_id=p.tenant_id AND route.project_id=p.id
    LEFT JOIN deployment_heads head ON head.tenant_id=p.tenant_id AND head.project_id=p.id
    LEFT JOIN deployments head_dep ON head_dep.id=head.deployment_id
    LEFT JOIN deployments active_dep ON active_dep.id=route.active_deployment_id
    LEFT JOIN node_reservations res ON res.deployment_id=head.deployment_id
    WHERE p.tenant_id=p_tenant AND p.id=p_project
$$;

-- Owner-only node control helpers.
CREATE FUNCTION set_execution_node_drain(p_node uuid, p_draining boolean) RETURNS boolean
LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    UPDATE execution_nodes SET draining=p_draining WHERE id=p_node;
    RETURN FOUND;
END $$;

CREATE FUNCTION set_execution_node_enabled(p_node uuid, p_enabled boolean) RETURNS boolean
LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    UPDATE execution_nodes SET enabled=p_enabled WHERE id=p_node;
    RETURN FOUND;
END $$;

-- Relocate a routed project from a disabled/fenced node to an eligible destination node.
CREATE FUNCTION relocate_private_project_route(p_project uuid, p_new_node uuid) RETURNS uuid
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
        SELECT coalesce(sum(cpu_millis),0), coalesce(sum(memory_mib),0)
            INTO reserved_cpu, reserved_memory
            FROM node_reservations WHERE node_id=p_new_node;
        IF reserved_cpu + release.cpu_millis * release.replicas > new_node.cpu_millis
           OR reserved_memory + release.memory_mib * release.replicas > new_node.memory_mib THEN
            RETURN NULL;
        END IF;
    END IF;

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

REVOKE ALL ON FUNCTION list_execution_nodes_summary(),
    read_project_topology(uuid,uuid),
    set_execution_node_drain(uuid,boolean),
    set_execution_node_enabled(uuid,boolean),
    relocate_private_project_route(uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION list_execution_nodes_summary(),
    read_project_topology(uuid,uuid) TO stratos_app;
