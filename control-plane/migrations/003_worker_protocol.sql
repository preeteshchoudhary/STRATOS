CREATE TABLE tenant_budgets (
    tenant_id uuid PRIMARY KEY REFERENCES tenants(id),
    max_cpu_millis integer NOT NULL DEFAULT 16000 CHECK (max_cpu_millis>0),
    max_memory_mib integer NOT NULL DEFAULT 32768 CHECK (max_memory_mib>0),
    max_pending integer NOT NULL DEFAULT 64 CHECK (max_pending BETWEEN 1 AND 256)
);
INSERT INTO tenant_budgets(tenant_id) SELECT id FROM tenants;
CREATE FUNCTION initialize_tenant_budget() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO tenant_budgets(tenant_id) VALUES(NEW.id);
    RETURN NEW;
END $$;
CREATE TRIGGER tenant_budget_after_insert AFTER INSERT ON tenants FOR EACH ROW EXECUTE FUNCTION initialize_tenant_budget();
CREATE INDEX deployments_by_tenant_state ON deployments(tenant_id,state);
GRANT SELECT ON tenant_budgets TO stratos_app;

-- Group roles have no login credentials. An operator grants each to a distinct worker login.
CREATE ROLE stratos_builder NOLOGIN;
CREATE ROLE stratos_executor NOLOGIN;
CREATE TABLE execution_nodes (
    id uuid PRIMARY KEY,
    login_name name NOT NULL UNIQUE,
    cpu_millis integer NOT NULL CHECK (cpu_millis > 0),
    memory_mib integer NOT NULL CHECK (memory_mib > 0),
    enabled boolean NOT NULL DEFAULT true
);
CREATE TABLE node_reservations (
    deployment_id uuid PRIMARY KEY REFERENCES deployments(id),
    node_id uuid NOT NULL REFERENCES execution_nodes(id),
    cpu_millis bigint NOT NULL CHECK (cpu_millis > 0),
    memory_mib bigint NOT NULL CHECK (memory_mib > 0)
);
CREATE INDEX reservations_by_node ON node_reservations(node_id);
CREATE FUNCTION claim_deployment_job(p_stage text,p_node uuid,p_cpu integer,p_memory integer)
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
BEGIN
    IF p_stage='runtime' AND pg_has_role(session_user,'stratos_executor','MEMBER') THEN
        SELECT * INTO STRICT n FROM execution_nodes WHERE id=p_node AND login_name=session_user AND enabled FOR UPDATE;
        IF p_cpu IS NULL OR p_memory IS NULL OR p_cpu<n.cpu_millis OR p_memory<n.memory_mib THEN
            RAISE EXCEPTION 'configured node capacity exceeds observed capacity';
        END IF;
        SELECT COALESCE(sum(cpu_millis),0),COALESCE(sum(memory_mib),0)
            INTO reserved_cpu,reserved_memory FROM node_reservations WHERE node_id=n.id;
    ELSIF p_stage <> 'build' OR NOT pg_has_role(session_user,'stratos_builder','MEMBER') THEN
        RAISE EXCEPTION 'unauthorized worker stage';
    END IF;
    SELECT q.* INTO j FROM deployment_jobs q JOIN deployments dp ON dp.id=q.deployment_id
        LEFT JOIN node_reservations r ON r.deployment_id=dp.id
        WHERE q.stage=p_stage AND (q.status='pending' OR (q.status='leased' AND q.lease_until<clock_timestamp()))
        AND (p_stage='build' OR r.node_id=n.id OR
             (r.node_id IS NULL AND reserved_cpu+dp.cpu_millis*dp.replicas<=n.cpu_millis
              AND reserved_memory+dp.memory_mib*dp.replicas<=n.memory_mib))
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
        'image_ref',d.image_ref,'lease',token,'stage',p_stage);
END $$;

CREATE FUNCTION record_deployment_step(p_id uuid,p_stage text,p_token uuid,p_state text,p_reason text,p_result jsonb)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog,public,pg_temp AS $$
DECLARE
    d deployments%ROWTYPE;
    j deployment_jobs%ROWTYPE;
    terminal_status text;
BEGIN
    IF NOT ((p_stage='build' AND pg_has_role(session_user,'stratos_builder','MEMBER')) OR
            (p_stage='runtime' AND pg_has_role(session_user,'stratos_executor','MEMBER') AND EXISTS
             (SELECT 1 FROM node_reservations r JOIN execution_nodes n ON n.id=r.node_id
              WHERE r.deployment_id=p_id AND n.login_name=session_user))) THEN
        RAISE EXCEPTION 'unauthorized worker';
    END IF;
    SELECT * INTO j FROM deployment_jobs WHERE deployment_id=p_id AND stage=p_stage FOR UPDATE;
    IF NOT FOUND OR j.status<>'leased' OR j.lease_id IS DISTINCT FROM p_token OR j.lease_until<=clock_timestamp() THEN
        RETURN false;
    END IF;
    SELECT * INTO STRICT d FROM deployments WHERE id=p_id FOR UPDATE;
    PERFORM 1 FROM deployment_heads WHERE deployment_id=p_id FOR SHARE;
    IF NOT FOUND THEN
        UPDATE deployments SET state='SUPERSEDED',updated_at=now() WHERE id=p_id;
        UPDATE deployment_jobs SET status='dead',lease_id=NULL,lease_until=NULL WHERE deployment_id=p_id AND stage=p_stage;
        INSERT INTO deployment_events(deployment_id,state,reason) VALUES(p_id,'SUPERSEDED','new desired deployment superseded worker');
        RETURN false;
    END IF;
    IF p_state='RENEW' THEN
        UPDATE deployment_jobs SET lease_until=clock_timestamp()+interval '90 seconds' WHERE deployment_id=p_id AND stage=p_stage;
        RETURN true;
    END IF;
    IF p_state='BUILD_PROGRESS' AND p_stage='build' AND d.state='BUILDING' THEN
        IF p_reason !~ '^vertex sha256:[0-9a-f]{64} (started|completed|cached)$' THEN
            RAISE EXCEPTION 'invalid normalized build progress';
        END IF;
        IF (SELECT count(*) FROM deployment_events WHERE deployment_id=p_id AND state='BUILD_PROGRESS') < 128 THEN
            INSERT INTO deployment_events(deployment_id,state,reason) VALUES(p_id,p_state,p_reason);
        END IF;
        RETURN true;
    END IF;
    IF p_state='FAILED' THEN
        terminal_status := 'dead';
    ELSIF p_stage='build' AND d.state='SIGNING' AND p_state='IMAGE_PUBLISHED' THEN
        IF coalesce(p_result->>'image','') !~ '^[a-z0-9][a-z0-9./:-]*@sha256:[0-9a-f]{64}$'
            OR (p_result#>>'{evidence,commit}') IS DISTINCT FROM d.commit_sha
            OR jsonb_typeof(p_result#>'{evidence,sbom}') IS DISTINCT FROM 'object' THEN
            RAISE EXCEPTION 'invalid immutable artifact evidence';
        END IF;
        UPDATE deployments SET image_ref=p_result->>'image',build_evidence=p_result->'evidence' WHERE id=p_id;
        INSERT INTO deployment_jobs(deployment_id,stage) VALUES(p_id,'runtime');
        terminal_status := 'done';
    ELSIF p_stage='runtime' AND d.state='VERIFYING' AND p_state='READY' THEN
        IF jsonb_typeof(p_result->'endpoints') IS DISTINCT FROM 'array' OR jsonb_array_length(p_result->'endpoints')<>d.replicas THEN
            RAISE EXCEPTION 'incomplete readiness evidence';
        END IF;
        UPDATE deployments SET endpoints=p_result->'endpoints' WHERE id=p_id;
        terminal_status := 'done';
    ELSIF NOT ((p_stage='build' AND ((d.state='FETCHING_SOURCE' AND p_state IN ('FETCHING_SOURCE','BUILDING')) OR
                       (d.state='BUILDING' AND p_state='SCANNING') OR (d.state='SCANNING' AND p_state='SIGNING')))
           OR (p_stage='runtime' AND ((d.state='SCHEDULING' AND p_state='STARTING') OR
                       (d.state='STARTING' AND p_state='VERIFYING')))) THEN
        RAISE EXCEPTION 'invalid deployment transition';
    END IF;
    IF terminal_status IS NOT NULL THEN
        UPDATE deployment_jobs SET status=terminal_status,lease_id=NULL,lease_until=NULL WHERE deployment_id=p_id AND stage=p_stage;
    END IF;
    UPDATE deployments SET state=p_state,updated_at=now() WHERE id=p_id;
    INSERT INTO deployment_events(deployment_id,state,reason) VALUES(p_id,p_state,p_reason);
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION claim_deployment_job(text,uuid,integer,integer),record_deployment_step(uuid,text,uuid,text,text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION claim_deployment_job(text,uuid,integer,integer),record_deployment_step(uuid,text,uuid,text,text,jsonb)
    TO stratos_builder,stratos_executor;

ALTER TABLE node_reservations ADD COLUMN cleanup_token uuid;
ALTER TABLE node_reservations ADD COLUMN cleanup_after timestamptz NOT NULL DEFAULT now();
ALTER TABLE node_reservations ADD COLUMN cleanup_attempts integer NOT NULL DEFAULT 0 CHECK(cleanup_attempts BETWEEN 0 AND 3);
CREATE FUNCTION claim_deployment_cleanup(p_node uuid) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    d deployments%ROWTYPE;
    token uuid := gen_random_uuid();
BEGIN
    SELECT dp.* INTO d FROM node_reservations r JOIN execution_nodes n ON n.id=r.node_id
        JOIN deployments dp ON dp.id=r.deployment_id JOIN deployment_heads h USING (tenant_id,project_id)
        JOIN deployments successor ON successor.id=h.deployment_id
        WHERE n.id=p_node AND n.login_name=session_user
        AND (dp.state IN ('FAILED','SUPERSEDED') OR (dp.state='READY' AND successor.id<>dp.id AND successor.state='READY'))
        AND r.cleanup_attempts<3 AND r.cleanup_after<=clock_timestamp()
        ORDER BY r.cleanup_after LIMIT 1 FOR UPDATE OF r SKIP LOCKED;
    IF NOT FOUND THEN RETURN NULL; END IF;
    UPDATE node_reservations SET cleanup_token=token,cleanup_after=now()+interval '5 minutes',
        cleanup_attempts=cleanup_attempts+1 WHERE deployment_id=d.id;
    RETURN jsonb_build_object('id',d.id,'project_id',d.project_id,'tenant_id',d.tenant_id,'token',token);
END $$;
CREATE FUNCTION finish_deployment_cleanup(p_id uuid,p_token uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    DELETE FROM node_reservations r USING execution_nodes n WHERE r.deployment_id=p_id AND r.cleanup_token=p_token
        AND n.id=r.node_id AND n.login_name=session_user;
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE deployments SET endpoints=NULL,state=CASE WHEN state='READY' THEN 'SUPERSEDED' ELSE state END,
        updated_at=now() WHERE id=p_id;
    INSERT INTO deployment_events(deployment_id,state,reason) SELECT id,state,'node confirmed removal of owned resources' FROM deployments WHERE id=p_id;
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION claim_deployment_cleanup(uuid),finish_deployment_cleanup(uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION claim_deployment_cleanup(uuid),finish_deployment_cleanup(uuid,uuid) TO stratos_executor;
