CREATE TABLE deployment_incidents (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL,
    project_id uuid NOT NULL,
    deployment_id uuid NOT NULL REFERENCES deployments(id),
    category text NOT NULL CHECK(category IN ('deployment_failed','canary_rollback')),
    status text NOT NULL DEFAULT 'open' CHECK(status IN ('open','resolved')),
    summary text NOT NULL CHECK(length(summary) BETWEEN 1 AND 200),
    opened_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    resolved_at timestamptz,
    FOREIGN KEY(tenant_id,project_id) REFERENCES projects(tenant_id,id),
    UNIQUE(deployment_id,category),
    CHECK((status='resolved')=(resolved_at IS NOT NULL))
);
CREATE INDEX deployment_incidents_by_project ON deployment_incidents(tenant_id,project_id,opened_at DESC);
GRANT SELECT ON deployment_incidents TO stratos_app;

CREATE FUNCTION record_deployment_incident() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE category_value text;
BEGIN
    IF NEW.state <> 'FAILED' THEN RETURN NEW; END IF;
    category_value := CASE WHEN NEW.reason LIKE 'canary error budget exceeded%' THEN 'canary_rollback'
                           ELSE 'deployment_failed' END;
    INSERT INTO deployment_incidents(tenant_id,project_id,deployment_id,category,summary)
      SELECT d.tenant_id,d.project_id,d.id,category_value,
        CASE WHEN category_value='canary_rollback'
             THEN 'Canary exceeded its error budget; baseline traffic was restored.'
             ELSE 'Deployment failed and may require operator attention.' END
      FROM deployments d WHERE d.id=NEW.deployment_id
      ON CONFLICT(deployment_id,category) DO NOTHING;
    RETURN NEW;
END $$;
CREATE TRIGGER deployment_failed_incident AFTER INSERT ON deployment_events
  FOR EACH ROW WHEN (NEW.state='FAILED') EXECUTE FUNCTION record_deployment_incident();
