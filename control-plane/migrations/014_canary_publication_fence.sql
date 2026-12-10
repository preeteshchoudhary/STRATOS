ALTER TABLE canary_rollouts ADD COLUMN publication text;
ALTER TABLE canary_rollouts ADD CONSTRAINT canary_publication_format
 CHECK(publication IS NULL OR publication ~ '^[0-9a-f]{32}$');

CREATE FUNCTION read_canary_rollouts(p_node uuid) RETURNS jsonb
LANGUAGE sql SECURITY DEFINER STABLE SET search_path=pg_catalog,public,pg_temp AS $$
 SELECT coalesce(jsonb_agg(jsonb_build_object(
   'deployment',c.deployment_id,'project',c.project_id,'hostname',r.hostname,
   'stage',c.stage,'weights',c.weights,'publication',c.publication,
   'sample_size',c.sample_size,'max_error_rate',c.max_error_rate,
   'candidate_endpoints',candidate.endpoints,'baseline_endpoints',baseline.endpoints
 ) ORDER BY r.hostname),'[]'::jsonb)
 FROM canary_rollouts c
 JOIN private_project_routes r ON r.project_id=c.project_id AND r.tenant_id=c.tenant_id AND r.node_id=p_node
 JOIN execution_nodes n ON n.id=p_node AND n.login_name=session_user AND n.enabled
 JOIN deployments candidate ON candidate.id=c.deployment_id AND candidate.state='READY'
 JOIN deployments baseline ON baseline.id=c.baseline_id AND baseline.state='READY'
 WHERE EXISTS(SELECT 1 FROM deployment_heads h WHERE h.deployment_id=c.deployment_id)
$$;

CREATE FUNCTION set_canary_publication(p_deployment uuid,p_stage smallint,p_publication text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
 UPDATE canary_rollouts c SET publication=p_publication
 FROM execution_nodes n
 WHERE c.deployment_id=p_deployment AND c.stage=p_stage AND n.login_name=session_user
 AND n.enabled AND n.id=(SELECT node_id FROM private_project_routes
   WHERE tenant_id=c.tenant_id AND project_id=c.project_id)
 AND p_publication ~ '^[0-9a-f]{32}$';
 RETURN FOUND;
END $$;

CREATE FUNCTION analyze_canary_publication(p_deployment uuid,p_stage smallint,p_publication text,
 p_candidate_requests bigint,p_candidate_errors bigint,p_baseline_requests bigint,p_baseline_errors bigint)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE result text;
BEGIN
 IF NOT EXISTS(SELECT 1 FROM canary_rollouts c JOIN private_project_routes r
   ON r.project_id=c.project_id AND r.tenant_id=c.tenant_id
   JOIN execution_nodes n ON n.id=r.node_id AND n.login_name=session_user AND n.enabled
   WHERE c.deployment_id=p_deployment AND c.stage=p_stage AND c.publication=p_publication) THEN
   RETURN 'stale';
 END IF;
 result := analyze_canary(p_deployment,p_stage,p_candidate_requests,p_candidate_errors,
   p_baseline_requests,p_baseline_errors);
 IF result='advance' THEN
   UPDATE canary_rollouts SET publication=NULL WHERE deployment_id=p_deployment AND stage=p_stage+1;
 END IF;
 RETURN result;
END $$;

REVOKE ALL ON FUNCTION read_canary_rollouts(uuid),set_canary_publication(uuid,smallint,text),
 analyze_canary_publication(uuid,smallint,text,bigint,bigint,bigint,bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION read_canary_rollouts(uuid),set_canary_publication(uuid,smallint,text),
 analyze_canary_publication(uuid,smallint,text,bigint,bigint,bigint,bigint) TO stratos_executor;
