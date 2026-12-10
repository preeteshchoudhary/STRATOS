-- Active releases get a bounded restart budget. A fourth distinct replica exit,
-- or three failed start attempts for one exit, restores the previous READY
-- release when one is still reserved on this node. The same exit is recorded
-- once so a restarted controller cannot spend the budget again.
ALTER TABLE deployment_incidents DROP CONSTRAINT deployment_incidents_category_check;
ALTER TABLE deployment_incidents ADD CONSTRAINT deployment_incidents_category_check
    CHECK (category IN ('deployment_failed','canary_rollback','crash_loop'));

CREATE OR REPLACE FUNCTION record_deployment_incident() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE category_value text;
BEGIN
    IF NEW.state <> 'FAILED' THEN RETURN NEW; END IF;
    category_value := CASE
        WHEN NEW.reason LIKE 'crash loop exceeded restart budget%' THEN 'crash_loop'
        WHEN NEW.reason LIKE 'canary error budget exceeded%' THEN 'canary_rollback'
        ELSE 'deployment_failed' END;
    INSERT INTO deployment_incidents(tenant_id,project_id,deployment_id,category,summary)
      SELECT d.tenant_id,d.project_id,d.id,category_value,
        CASE category_value
             WHEN 'canary_rollback' THEN 'Canary exceeded its error budget; baseline traffic was restored.'
             WHEN 'crash_loop' THEN CASE
                 WHEN NEW.reason LIKE '%previous release restored'
                 THEN 'Active release exceeded its restart budget; the previous release was restored.'
                 ELSE 'Active release exceeded its restart budget and was removed from service.' END
             ELSE 'Deployment failed and may require operator attention.' END
      FROM deployments d WHERE d.id=NEW.deployment_id
      ON CONFLICT(deployment_id,category) DO NOTHING;
    RETURN NEW;
END $$;

CREATE TABLE replica_exit_observations (
    deployment_id uuid NOT NULL REFERENCES deployments(id),
    replica_index integer NOT NULL CHECK (replica_index BETWEEN 0 AND 19),
    exit_identity text NOT NULL CHECK (exit_identity ~ '^[0-9a-f]{12}:[0-9]{1,20}$'),
    action text NOT NULL CHECK (action IN ('restart','rollback','failed')),
    restart_attempts integer NOT NULL DEFAULT 0 CHECK (restart_attempts BETWEEN 0 AND 3),
    next_restart_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (deployment_id, replica_index, exit_identity)
);

-- Caller holds the deployment and head locks. One terminal decision per release.
CREATE FUNCTION apply_crash_loop_terminal(p_node uuid, p_deployment uuid) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    current deployments%ROWTYPE;
    route private_project_routes%ROWTYPE;
    retained deployments%ROWTYPE;
    reason text;
BEGIN
    SELECT * INTO current FROM deployments WHERE id=p_deployment FOR UPDATE;
    IF NOT FOUND OR current.state<>'READY' OR NOT EXISTS(
        SELECT 1 FROM deployment_heads WHERE deployment_id=current.id) THEN
        RETURN 'inactive';
    END IF;
    SELECT * INTO route FROM private_project_routes
        WHERE tenant_id=current.tenant_id AND project_id=current.project_id AND node_id=p_node
        FOR UPDATE;
    IF FOUND AND route.active_deployment_id IS DISTINCT FROM current.id THEN
        RETURN 'inactive';
    END IF;
    IF FOUND AND route.previous_deployment_id IS NOT NULL THEN
        SELECT * INTO retained FROM deployments WHERE id=route.previous_deployment_id FOR UPDATE;
        IF retained.state='READY' AND retained.endpoints IS NOT NULL AND EXISTS(
            SELECT 1 FROM node_reservations slot
            WHERE slot.deployment_id=retained.id AND slot.node_id=p_node AND slot.cleanup_token IS NULL) THEN
            UPDATE deployment_heads SET deployment_id=retained.id
                WHERE tenant_id=current.tenant_id AND project_id=current.project_id
                  AND deployment_id=current.id;
            IF NOT FOUND THEN RETURN 'inactive'; END IF;
            reason := 'crash loop exceeded restart budget; previous release restored';
        END IF;
    END IF;
    IF reason IS NULL THEN
        reason := 'crash loop exceeded restart budget; no previous release';
    END IF;
    UPDATE deployments SET state='FAILED',updated_at=now() WHERE id=current.id;
    UPDATE node_reservations SET cleanup_after=clock_timestamp()+interval '30 seconds'
        WHERE deployment_id=current.id AND node_id=p_node AND cleanup_token IS NULL;
    INSERT INTO deployment_events(deployment_id,state,reason) VALUES(current.id,'FAILED',reason);
    RETURN CASE WHEN reason LIKE '%previous release restored' THEN 'rollback' ELSE 'failed' END;
END $$;

CREATE FUNCTION release_accepts_crash_recovery(p_node uuid, p_deployment uuid, p_index integer)
RETURNS boolean LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    current deployments%ROWTYPE;
BEGIN
    IF NOT (pg_has_role(session_user,'stratos_executor','MEMBER') AND EXISTS(
        SELECT 1 FROM execution_nodes
        WHERE id=p_node AND login_name=session_user AND enabled)) THEN
        RAISE EXCEPTION 'unauthorized worker';
    END IF;
    IF p_index IS NULL OR p_index < 0 OR p_index > 19 THEN
        RAISE EXCEPTION 'invalid replica observation';
    END IF;
    SELECT d.* INTO current FROM deployments d
        JOIN deployment_heads h ON h.deployment_id=d.id
        JOIN node_reservations r ON r.deployment_id=d.id AND r.node_id=p_node AND r.cleanup_token IS NULL
        JOIN execution_nodes n ON n.id=r.node_id AND n.enabled AND n.login_name=session_user
        WHERE d.id=p_deployment AND d.state='READY' AND p_index < d.replicas
        FOR UPDATE OF h, d;
    IF NOT FOUND THEN RETURN false; END IF;
    IF EXISTS(SELECT 1 FROM private_project_routes route
              WHERE route.tenant_id=current.tenant_id AND route.project_id=current.project_id
                AND route.active_deployment_id IS DISTINCT FROM current.id) THEN
        RETURN false;
    END IF;
    IF EXISTS(SELECT 1 FROM canary_rollouts rollout
              WHERE rollout.project_id=current.project_id) THEN
        RETURN false;
    END IF;
    IF EXISTS(SELECT 1 FROM rolling_release_requests rolling
              JOIN deployment_jobs job ON job.deployment_id=rolling.deployment_id AND job.stage='runtime'
              WHERE job.status IN ('pending','leased')
                AND (rolling.base_deployment_id=current.id OR rolling.deployment_id=current.id)) THEN
        RETURN false;
    END IF;
    RETURN true;
END $$;

CREATE FUNCTION observe_replica_exit(p_node uuid, p_deployment uuid, p_index integer, p_exit text)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    existing text;
    prior integer;
    decision text;
BEGIN
    IF p_exit !~ '^[0-9a-f]{12}:[0-9]{1,20}$' THEN
        RAISE EXCEPTION 'invalid replica observation';
    END IF;
    -- Serialize observations for one replica before taking the deployment lock.
    PERFORM pg_advisory_xact_lock(hashtextextended(p_deployment::text || ':' || p_index::text, 0));
    PERFORM 1 FROM replica_exit_observations
        WHERE deployment_id=p_deployment AND replica_index=p_index AND exit_identity=p_exit
        FOR UPDATE;
    SELECT action INTO existing FROM replica_exit_observations
        WHERE deployment_id=p_deployment AND replica_index=p_index AND exit_identity=p_exit;
    IF NOT release_accepts_crash_recovery(p_node,p_deployment,p_index) THEN
        RETURN coalesce(existing,'inactive');
    END IF;
    IF existing IS NOT NULL THEN RETURN existing; END IF;
    SELECT count(*) INTO prior FROM replica_exit_observations
        WHERE deployment_id=p_deployment AND replica_index=p_index;
    IF prior < 3 THEN
        INSERT INTO replica_exit_observations(deployment_id,replica_index,exit_identity,action)
            VALUES(p_deployment,p_index,p_exit,'restart');
        INSERT INTO deployment_events(deployment_id,state,reason)
            VALUES(p_deployment,'READY',format('replica %s restart %s authorized',p_index,prior+1));
        RETURN 'restart';
    END IF;
    decision := apply_crash_loop_terminal(p_node,p_deployment);
    IF decision IN ('rollback','failed') THEN
        INSERT INTO replica_exit_observations(deployment_id,replica_index,exit_identity,action)
            VALUES(p_deployment,p_index,p_exit,decision);
    END IF;
    RETURN decision;
END $$;

CREATE FUNCTION claim_replica_restart(p_node uuid, p_deployment uuid, p_index integer, p_exit text)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    observed replica_exit_observations%ROWTYPE;
BEGIN
    IF p_exit !~ '^[0-9a-f]{12}:[0-9]{1,20}$' THEN
        RAISE EXCEPTION 'invalid replica observation';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(p_deployment::text || ':' || p_index::text, 0));
    SELECT * INTO observed FROM replica_exit_observations
        WHERE deployment_id=p_deployment AND replica_index=p_index AND exit_identity=p_exit
        FOR UPDATE;
    IF NOT release_accepts_crash_recovery(p_node,p_deployment,p_index) THEN
        RETURN 'inactive';
    END IF;
    IF NOT FOUND THEN RETURN 'inactive'; END IF;
    IF observed.action <> 'restart' THEN RETURN observed.action; END IF;
    IF observed.restart_attempts >= 3 THEN RETURN 'exhausted'; END IF;
    IF observed.next_restart_at > clock_timestamp() THEN RETURN 'wait'; END IF;
    UPDATE replica_exit_observations
        SET restart_attempts=restart_attempts+1,
            next_restart_at=clock_timestamp()+make_interval(secs => (power(2, restart_attempts))::int)
        WHERE deployment_id=p_deployment AND replica_index=p_index AND exit_identity=p_exit;
    RETURN 'claimed';
END $$;

CREATE FUNCTION record_replica_restart_failure(p_node uuid, p_deployment uuid, p_index integer, p_exit text)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    observed replica_exit_observations%ROWTYPE;
    decision text;
BEGIN
    IF p_exit !~ '^[0-9a-f]{12}:[0-9]{1,20}$' THEN
        RAISE EXCEPTION 'invalid replica observation';
    END IF;
    IF NOT (pg_has_role(session_user,'stratos_executor','MEMBER') AND EXISTS(
        SELECT 1 FROM execution_nodes WHERE id=p_node AND login_name=session_user AND enabled)) THEN
        RAISE EXCEPTION 'unauthorized worker';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(p_deployment::text || ':' || p_index::text, 0));
    SELECT * INTO observed FROM replica_exit_observations
        WHERE deployment_id=p_deployment AND replica_index=p_index AND exit_identity=p_exit
        FOR UPDATE;
    IF NOT FOUND OR observed.action <> 'restart' THEN
        RETURN coalesce(observed.action,'inactive');
    END IF;
    IF observed.restart_attempts < 3 THEN RETURN 'retry'; END IF;
    IF NOT release_accepts_crash_recovery(p_node,p_deployment,p_index) THEN
        RETURN 'inactive';
    END IF;
    decision := apply_crash_loop_terminal(p_node,p_deployment);
    IF decision IN ('rollback','failed') THEN
        UPDATE replica_exit_observations SET action=decision
            WHERE deployment_id=p_deployment AND replica_index=p_index AND exit_identity=p_exit
              AND action='restart';
    END IF;
    RETURN decision;
END $$;

REVOKE ALL ON FUNCTION apply_crash_loop_terminal(uuid,uuid),
    release_accepts_crash_recovery(uuid,uuid,integer),
    observe_replica_exit(uuid,uuid,integer,text),
    claim_replica_restart(uuid,uuid,integer,text),
    record_replica_restart_failure(uuid,uuid,integer,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION observe_replica_exit(uuid,uuid,integer,text),
    claim_replica_restart(uuid,uuid,integer,text),
    record_replica_restart_failure(uuid,uuid,integer,text) TO stratos_executor;
