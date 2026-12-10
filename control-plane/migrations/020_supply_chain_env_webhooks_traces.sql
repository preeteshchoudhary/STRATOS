CREATE TABLE project_env_vars (
    tenant_id uuid NOT NULL,
    project_id uuid NOT NULL,
    var_key text NOT NULL CHECK (var_key ~ '^[A-Z][A-Z0-9_]{0,63}$'),
    var_value text NOT NULL CHECK (length(var_value) <= 4096),
    is_secret boolean NOT NULL DEFAULT false,
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (project_id, var_key),
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects(tenant_id, id)
);

CREATE TABLE deployment_scan_findings (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL,
    project_id uuid NOT NULL,
    deployment_id uuid NOT NULL REFERENCES deployments(id),
    scanner text NOT NULL CHECK (scanner IN ('trivy','syft','cosign')),
    status text NOT NULL CHECK (status IN ('passed','rejected')),
    high_count integer NOT NULL DEFAULT 0 CHECK (high_count >= 0),
    critical_count integer NOT NULL DEFAULT 0 CHECK (critical_count >= 0),
    secret_count integer NOT NULL DEFAULT 0 CHECK (secret_count >= 0),
    sbom_package_count integer NOT NULL DEFAULT 0 CHECK (sbom_package_count >= 0),
    summary text NOT NULL CHECK (length(summary) BETWEEN 1 AND 512),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects(tenant_id, id)
);
CREATE INDEX scan_findings_by_deployment ON deployment_scan_findings(tenant_id, project_id, deployment_id);

CREATE FUNCTION record_scan_finding(
    p_deployment uuid, p_scanner text, p_status text,
    p_high integer, p_critical integer, p_secrets integer, p_packages integer, p_summary text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    IF NOT pg_has_role(session_user, 'stratos_builder', 'MEMBER') THEN
        RAISE EXCEPTION 'unauthorized scanner writer';
    END IF;
    INSERT INTO deployment_scan_findings(
        tenant_id, project_id, deployment_id, scanner, status,
        high_count, critical_count, secret_count, sbom_package_count, summary)
    SELECT tenant_id, project_id, id, p_scanner, p_status,
        p_high, p_critical, p_secrets, p_packages, p_summary
    FROM deployments WHERE id=p_deployment;
    RETURN FOUND;
END $$;

CREATE TABLE github_webhook_deliveries (
    delivery_id text PRIMARY KEY CHECK (length(delivery_id) BETWEEN 1 AND 128),
    event_type text NOT NULL CHECK (length(event_type) BETWEEN 1 AND 64),
    repository text NOT NULL,
    commit_sha text CHECK (commit_sha IS NULL OR commit_sha ~ '^[0-9a-f]{40}$'),
    project_id uuid,
    accepted boolean NOT NULL DEFAULT false,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE observability_traces (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id uuid NOT NULL,
    project_id uuid,
    deployment_id uuid,
    trace_id text NOT NULL CHECK (trace_id ~ '^[0-9a-f]{32}$'),
    span_name text NOT NULL CHECK (length(span_name) BETWEEN 1 AND 128),
    status text NOT NULL CHECK (status IN ('ok','error')),
    duration_ms integer NOT NULL DEFAULT 0 CHECK (duration_ms >= 0),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX observability_traces_by_tenant ON observability_traces(tenant_id, recorded_at DESC);

REVOKE ALL ON FUNCTION record_scan_finding(uuid,text,text,integer,integer,integer,integer,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION record_scan_finding(uuid,text,text,integer,integer,integer,integer,text) TO stratos_builder;

CREATE FUNCTION read_deployment_env_vars(p_node uuid, p_deployment uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
    SELECT coalesce(jsonb_object_agg(v.var_key, v.var_value), '{}'::jsonb)
    FROM project_env_vars v
    JOIN deployments d ON d.project_id=v.project_id AND d.tenant_id=v.tenant_id
    JOIN node_reservations r ON r.deployment_id=d.id AND r.node_id=p_node AND r.cleanup_token IS NULL
    JOIN execution_nodes n ON n.id=r.node_id AND n.login_name=session_user AND n.enabled
    WHERE d.id=p_deployment
$$;
REVOKE ALL ON FUNCTION read_deployment_env_vars(uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION read_deployment_env_vars(uuid,uuid) TO stratos_executor;

GRANT SELECT, INSERT, UPDATE, DELETE ON project_env_vars TO stratos_app;
GRANT SELECT ON deployment_scan_findings TO stratos_app;
GRANT SELECT, INSERT ON github_webhook_deliveries TO stratos_app;
GRANT SELECT, INSERT ON observability_traces TO stratos_app;
