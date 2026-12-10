CREATE TABLE approved_sources (
    tenant_id uuid NOT NULL,
    project_id uuid NOT NULL,
    repository text NOT NULL CHECK (repository ~ '^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$'),
    commit_sha text NOT NULL CHECK (commit_sha ~ '^[0-9a-f]{40}$'),
    approved_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, project_id),
    FOREIGN KEY (tenant_id,project_id) REFERENCES projects(tenant_id,id)
);
CREATE TABLE deployments (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL,
    project_id uuid NOT NULL,
    actor_id uuid NOT NULL,
    request_key uuid NOT NULL,
    repository text NOT NULL,
    commit_sha text NOT NULL CHECK (commit_sha ~ '^[0-9a-f]{40}$'),
    spec_version bigint NOT NULL CHECK (spec_version > 0),
    replicas integer NOT NULL CHECK (replicas BETWEEN 1 AND 20),
    cpu_millis integer NOT NULL CHECK (cpu_millis BETWEEN 10 AND 8000),
    memory_mib integer NOT NULL CHECK (memory_mib BETWEEN 16 AND 16384),
    state text NOT NULL DEFAULT 'QUEUED' CHECK (state IN
      ('QUEUED','FETCHING_SOURCE','BUILDING','SCANNING','SIGNING','IMAGE_PUBLISHED',
       'SCHEDULING','STARTING','VERIFYING','READY','FAILED','SUPERSEDED')),
    image_ref text CHECK (image_ref ~ '^[a-z0-9][a-z0-9./:-]*@sha256:[0-9a-f]{64}$'),
    build_evidence jsonb,
    endpoints jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id,project_id,request_key),
    UNIQUE (tenant_id,project_id,id),
    FOREIGN KEY (tenant_id,project_id) REFERENCES projects(tenant_id,id),
    FOREIGN KEY (tenant_id,actor_id) REFERENCES memberships
);
CREATE TABLE deployment_heads (
    tenant_id uuid NOT NULL,
    project_id uuid NOT NULL,
    deployment_id uuid NOT NULL,
    PRIMARY KEY (tenant_id,project_id),
    FOREIGN KEY (tenant_id,project_id,deployment_id) REFERENCES deployments(tenant_id,project_id,id)
);
CREATE TABLE deployment_jobs (
    deployment_id uuid NOT NULL REFERENCES deployments(id),
    stage text NOT NULL CHECK (stage IN ('build','runtime')),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','leased','done','dead')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 3),
    lease_id uuid,
    lease_until timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (deployment_id,stage),
    CHECK ((status='leased') = (lease_id IS NOT NULL AND lease_until IS NOT NULL))
);
CREATE INDEX deploy_job_claim ON deployment_jobs(stage,created_at) WHERE status IN ('pending','leased');
CREATE TABLE deployment_events (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    deployment_id uuid NOT NULL REFERENCES deployments(id),
    state text NOT NULL,
    reason text NOT NULL CHECK (length(reason) BETWEEN 1 AND 256),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX deployment_event_replay ON deployment_events(deployment_id,seq);
GRANT SELECT ON approved_sources,deployments,deployment_heads,deployment_events TO stratos_app;
GRANT INSERT (tenant_id,project_id,actor_id,request_key,repository,commit_sha,spec_version,replicas,cpu_millis,memory_mib)
    ON deployments TO stratos_app;
GRANT INSERT,UPDATE ON deployment_heads TO stratos_app;
GRANT INSERT (deployment_id,stage) ON deployment_jobs TO stratos_app;
GRANT INSERT (deployment_id,state,reason) ON deployment_events TO stratos_app;
