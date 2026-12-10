-- PostgreSQL publishes the wake-up only after the job transaction commits.
-- The queue and its lease remain the source of truth.
CREATE FUNCTION notify_deployment_job() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    PERFORM pg_notify('stratos_' || NEW.stage || '_jobs', '');
    RETURN NULL;
END $$;

REVOKE ALL ON FUNCTION notify_deployment_job() FROM PUBLIC;

CREATE TRIGGER notify_new_deployment_job
AFTER INSERT ON deployment_jobs
FOR EACH ROW WHEN (NEW.status='pending')
EXECUTE FUNCTION notify_deployment_job();
