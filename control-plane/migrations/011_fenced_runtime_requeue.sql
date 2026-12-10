-- The database owner must first fence the old runtime outside PostgreSQL.
-- A missed heartbeat never proves removal of an external workload.
CREATE FUNCTION requeue_fenced_runtime_job(p_deployment uuid, p_old_node uuid)
RETURNS boolean LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    job deployment_jobs%ROWTYPE;
    release deployments%ROWTYPE;
BEGIN
    -- Claims lock their node before their job. Keep the same order.
    PERFORM 1 FROM execution_nodes WHERE id=p_old_node AND NOT enabled FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;

    SELECT * INTO job FROM deployment_jobs
    WHERE deployment_id=p_deployment AND stage='runtime' FOR UPDATE;
    IF NOT FOUND OR job.status<>'leased' OR job.lease_until>clock_timestamp()
        OR job.attempts>=3 THEN
        RETURN false;
    END IF;

    SELECT * INTO STRICT release FROM deployments WHERE id=p_deployment FOR UPDATE;
    IF release.state NOT IN ('SCHEDULING','STARTING','VERIFYING') OR release.endpoints IS NOT NULL
        OR EXISTS (SELECT 1 FROM private_project_routes WHERE project_id=release.project_id)
        OR EXISTS (SELECT 1 FROM rolling_release_requests WHERE deployment_id=p_deployment) THEN
        RETURN false;
    END IF;
    PERFORM 1 FROM deployment_heads WHERE deployment_id=p_deployment FOR SHARE;
    IF NOT FOUND THEN RETURN false; END IF;

    DELETE FROM node_reservations
    WHERE deployment_id=p_deployment AND node_id=p_old_node AND cleanup_token IS NULL;
    IF NOT FOUND THEN RETURN false; END IF;

    UPDATE deployments SET state='IMAGE_PUBLISHED',updated_at=now() WHERE id=p_deployment;
    UPDATE deployment_jobs
    SET status='pending',lease_id=NULL,lease_until=NULL,created_at=clock_timestamp()
    WHERE deployment_id=p_deployment AND stage='runtime';
    INSERT INTO deployment_events(deployment_id,state,reason)
    VALUES(p_deployment,'IMAGE_PUBLISHED','owner requeued runtime work after fencing its execution node');
    RETURN true;
END $$;

REVOKE ALL ON FUNCTION requeue_fenced_runtime_job(uuid,uuid) FROM PUBLIC;

CREATE TRIGGER notify_requeued_deployment_job
AFTER UPDATE OF status ON deployment_jobs
FOR EACH ROW WHEN (NEW.status='pending' AND OLD.status IS DISTINCT FROM NEW.status)
EXECUTE FUNCTION notify_deployment_job();
