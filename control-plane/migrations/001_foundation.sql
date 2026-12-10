CREATE TABLE tenants (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    slug text NOT NULL UNIQUE CHECK (length(slug) <= 63 AND slug ~ '^[a-z][a-z0-9]*(-[a-z0-9]+)*$')
);
CREATE TABLE users (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL UNIQUE CHECK (length(name) BETWEEN 1 AND 128)
);
CREATE TABLE memberships (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    user_id uuid NOT NULL REFERENCES users(id),
    role text NOT NULL CHECK (role IN ('editor','viewer')),
    PRIMARY KEY (tenant_id, user_id)
);
CREATE TABLE api_tokens (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL,
    user_id uuid NOT NULL,
    digest bytea UNIQUE NOT NULL CHECK (octet_length(digest) = 32),
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz,
    FOREIGN KEY (tenant_id, user_id) REFERENCES memberships
);
CREATE TABLE projects (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    slug text NOT NULL CHECK (length(slug) <= 63 AND slug ~ '^[a-z][a-z0-9]*(-[a-z0-9]+)*$'),
    replicas integer NOT NULL CHECK (replicas BETWEEN 1 AND 20),
    cpu_millis integer NOT NULL CHECK (cpu_millis BETWEEN 10 AND 8000),
    memory_mib integer NOT NULL CHECK (memory_mib BETWEEN 16 AND 16384),
    desired_generation bigint NOT NULL DEFAULT 1 CHECK (desired_generation > 0),
    observed_generation bigint NOT NULL DEFAULT 0 CHECK (observed_generation BETWEEN 0 AND desired_generation),
    resource_version bigint NOT NULL DEFAULT 1 CHECK (resource_version > 0),
    state text NOT NULL DEFAULT 'CONFIGURED' CHECK (state = 'CONFIGURED'),
    last_reconciled_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, id),
    UNIQUE (tenant_id, slug)
);
CREATE TABLE audit_records (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id uuid NOT NULL,
    project_id uuid NOT NULL,
    actor_id uuid NOT NULL,
    action text NOT NULL CHECK (action IN ('project.created','project.updated')),
    resource_version bigint NOT NULL CHECK (resource_version > 0),
    recorded_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, project_id, resource_version),
    FOREIGN KEY (tenant_id, project_id) REFERENCES projects(tenant_id, id),
    FOREIGN KEY (tenant_id, actor_id) REFERENCES memberships
);
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO stratos_app;
GRANT SELECT ON memberships, api_tokens, projects TO stratos_app;
GRANT INSERT (tenant_id,slug,replicas,cpu_millis,memory_mib) ON projects TO stratos_app;
GRANT UPDATE (replicas,cpu_millis,memory_mib,desired_generation,resource_version,updated_at) ON projects TO stratos_app;
GRANT INSERT (tenant_id,project_id,actor_id,action,resource_version) ON audit_records TO stratos_app;
