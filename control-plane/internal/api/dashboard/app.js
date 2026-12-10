const byId = (id) => document.getElementById(id);
const connectForm = byId("connect");
const connectCard = byId("connect-card");
const workspace = byId("workspace");
const statusLine = byId("status");
const projectsSelect = byId("projects");
const historySelect = byId("history");
const eventsList = byId("events");
const incidentsList = byId("incidents");
const deployForm = byId("deploy");
const moreBtn = byId("more");
const base = "/api/v1/projects";

let session;
let watch;
let pendingDeploy;
let activeView = "overview";
let activeEtag = '"1"';

async function request(current, path, options = {}) {
  const response = await fetch(path, {
    ...options,
    signal: options.signal ?? current.abort.signal,
    headers: { ...options.headers, Authorization: "Bearer " + current.token },
  });
  if (response.status === 204) return null;
  const text = await response.text();
  if (options.rawText) {
    if (!response.ok) throw Object.assign(new Error("Request failed"), { status: response.status });
    return text;
  }
  const data = text ? JSON.parse(text) : {};
  if (!response.ok) {
    throw Object.assign(new Error(data.error ?? "Request failed"), { status: response.status });
  }
  return { data, headers: response.headers };
}

function setHealthPill(text, ok) {
  const pill = byId("health-pill");
  pill.textContent = text;
  pill.classList.toggle("danger", ok === false);
}

async function probeReadiness() {
  try {
    const resp = await fetch("/readyz");
    setHealthPill(resp.status === 204 ? "API Ready" : `API HTTP ${resp.status}`, resp.status === 204);
  } catch {
    setHealthPill("API Unreachable", false);
  }
}

void probeReadiness();

function report(current, error) {
  if (session !== current || error.name === "AbortError") return;
  setHealthPill(error.status ? `API Error ${error.status}` : "API Unreachable", false);
  if (error.status === 401) disconnect();
  statusLine.textContent = error.message;
  byId("live-status").textContent = error.message;
}

function disconnect() {
  session?.abort.abort();
  watch?.abort();
  session = undefined;
  watch = undefined;
  pendingDeploy = undefined;
  projectsSelect.replaceChildren();
  historySelect.replaceChildren();
  eventsList.replaceChildren();
  incidentsList.replaceChildren();
  byId("commit").value = "";
  workspace.hidden = true;
  connectCard.hidden = false;
  byId("disconnect").hidden = true;
  byId("role-badge").hidden = true;
  statusLine.textContent = "";
  byId("live-status").textContent = "";
  void probeReadiness();
}

function kvRow(label, value) {
  const row = document.createElement("div");
  row.className = "kv-row";
  const k = document.createElement("span");
  k.textContent = label;
  const v = document.createElement("span");
  v.textContent = value ?? "—";
  row.append(k, v);
  return row;
}

function kpiCard(label, value) {
  const div = document.createElement("div");
  div.className = "kpi";
  const l = document.createElement("div");
  l.className = "label";
  l.textContent = label;
  const v = document.createElement("div");
  v.className = "val";
  v.textContent = String(value);
  div.append(l, v);
  return div;
}

function makeTimelineItem(timestamp, title, actionEl) {
  const li = document.createElement("li");
  const left = document.createElement("div");
  if (timestamp) {
    const t = document.createElement("time");
    t.dateTime = timestamp;
    t.textContent = new Date(timestamp).toLocaleString();
    left.append(t);
  }
  const body = document.createElement("span");
  body.textContent = title;
  left.append(body);
  li.append(left);
  if (actionEl) li.append(actionEl);
  return li;
}

async function loadProjects(current) {
  moreBtn.disabled = true;
  try {
    const res = await request(current, base + "?after=" + encodeURIComponent(current.cursor));
    if (session !== current) return;
    const data = res.data;
    for (const project of data.projects) {
      current.projects.set(project.id, project);
      projectsSelect.add(new Option(project.slug, project.id));
      current.cursor = project.slug;
    }
    current.role = data.role;
    byId("role-badge").textContent = current.role.toUpperCase();
    byId("role-badge").hidden = false;
    byId("create-project-box").hidden = current.role !== "editor";
    moreBtn.hidden = data.projects.length < 50;
  } finally {
    if (session === current) moreBtn.disabled = false;
  }
}

function pathForProject() {
  return base + "/" + projectsSelect.value;
}

function switchView(name) {
  activeView = name;
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === name);
  });
  document.querySelectorAll(".view-pane").forEach((pane) => {
    pane.hidden = pane.id !== "view-" + name;
  });
}

document.querySelectorAll(".nav-item").forEach((btn) => {
  btn.addEventListener("click", () => switchView(btn.dataset.view));
});

function renderOverview(overview, project, incidentItems) {
  byId("overview-kpis").replaceChildren(
    kpiCard("Projects", overview.project_count),
    kpiCard("Ready Releases", overview.ready_deployments),
    kpiCard("In-Flight", overview.active_deployments),
    kpiCard("Failed Releases", overview.failed_deployments),
    kpiCard("Open Incidents", overview.open_incidents),
    kpiCard("Healthy Nodes", `${overview.healthy_nodes}/${overview.total_nodes}`),
  );
  if (project) {
    byId("spec-summary").replaceChildren(
      kvRow("Project ID", project.id),
      kvRow("Desired Generation", project.desired_generation),
      kvRow("Observed Generation", project.observed_generation),
      kvRow("Resource Version", project.resource_version),
      kvRow("State", project.state),
    );
    const editSpec = byId("edit-spec");
    if (session?.role === "editor") {
      editSpec.hidden = false;
      if (document.activeElement?.closest("#edit-spec") !== editSpec) {
        byId("spec-replicas").value = project.spec.replicas;
        byId("spec-cpu").value = project.spec.cpu_millis;
        byId("spec-mem").value = project.spec.memory_mib;
      }
    } else {
      editSpec.hidden = true;
    }
  }
  const open = incidentItems.filter((i) => i.status === "open").slice(0, 5);
  byId("overview-incidents").replaceChildren(
    ...(open.length ? open.map((i) => makeTimelineItem(i.opened_at, `${i.category} · ${i.summary}`)) : [makeTimelineItem("", "No open incidents.")])
  );
}

function renderTopology(topo, nodes) {
  byId("topology-details").replaceChildren(
    kvRow("Private Hostname", topo.hostname ?? "unrouted"),
    kvRow("Assigned Node", topo.node_id ?? "unassigned"),
    kvRow("Reserved Node", topo.reserved_node_id ?? "none"),
    kvRow("Active Deployment", topo.active_deployment_id ?? "none"),
    kvRow("Retained Previous", topo.previous_deployment_id ?? "none"),
    kvRow("Head Deployment", topo.head_deployment_id ? `${topo.head_deployment_id} (${topo.head_state})` : "none"),
    kvRow("Active Endpoints", (topo.active_endpoints || []).map((e) => `127.0.0.1:${e.port}`).join(", ") || "none"),
  );
  byId("nodes-list").replaceChildren(
    ...(nodes.length ? nodes.map((n) => {
      const card = document.createElement("div");
      card.className = "node-card";
      const cpuPct = Math.min(100, Math.round((n.reserved_cpu_millis / Math.max(1, n.cpu_millis)) * 100));
      const memPct = Math.min(100, Math.round((n.reserved_memory_mib / Math.max(1, n.memory_mib)) * 100));
      const statusTxt = !n.enabled ? "DISABLED" : n.draining ? "DRAINING" : n.heartbeat_fresh ? "READY" : "STALE";
      const head = document.createElement("div");
      head.className = "row";
      const title = document.createElement("strong");
      title.textContent = n.id.slice(0, 13) + "…";
      const badge = document.createElement("span");
      badge.className = "badge";
      badge.textContent = statusTxt;
      head.append(title, badge);
      const cpuLabel = document.createElement("div");
      cpuLabel.className = "muted";
      cpuLabel.textContent = `CPU ${n.reserved_cpu_millis}/${n.cpu_millis} mCPU (${cpuPct}%)`;
      const cpuTrack = document.createElement("div");
      cpuTrack.className = "bar-track";
      const cpuFill = document.createElement("div");
      cpuFill.className = "bar-fill" + (cpuPct > 85 ? " warn" : "");
      cpuFill.style.width = `${cpuPct}%`;
      cpuTrack.append(cpuFill);
      const memLabel = document.createElement("div");
      memLabel.className = "muted";
      memLabel.textContent = `RAM ${n.reserved_memory_mib}/${n.memory_mib} MiB (${memPct}%)`;
      const memTrack = document.createElement("div");
      memTrack.className = "bar-track";
      const memFill = document.createElement("div");
      memFill.className = "bar-fill" + (memPct > 85 ? " warn" : "");
      memFill.style.width = `${memPct}%`;
      memTrack.append(memFill);
      card.append(head, cpuLabel, cpuTrack, memLabel, memTrack);
      return card;
    }) : [makeTimelineItem("", "No execution nodes enrolled.")])
  );
}

function renderProvenance(prov) {
  if (!prov) {
    byId("provenance-details").replaceChildren(kvRow("Status", "Select a deployment to inspect provenance."));
    byId("scan-findings").replaceChildren();
    return;
  }
  byId("provenance-details").replaceChildren(
    kvRow("Deployment", prov.deployment_id),
    kvRow("Commit SHA", prov.commit),
    kvRow("Immutable Image", prov.image_ref ?? "pending"),
    kvRow("Context SHA-256", prov.context_sha256 || "—"),
    kvRow("Dockerfile SHA-256", prov.dockerfile_sha256 || "—"),
    kvRow("SBOM SHA-256", prov.sbom_sha256 || "—"),
    kvRow("SBOM Format / Packages", prov.sbom_format ? `${prov.sbom_format} (${prov.sbom_packages} packages)` : "—"),
  );
  byId("scan-findings").replaceChildren(
    ...(prov.findings.length ? prov.findings.map((f) =>
      makeTimelineItem(f.recorded_at, `${f.scanner.toUpperCase()} · ${f.status} · HIGH=${f.high_count} CRIT=${f.critical_count} SECRETS=${f.secret_count} · ${f.summary}`)
    ) : [makeTimelineItem("", "No scan findings recorded yet for this release.")])
  );
}

function renderAutoscale(asData) {
  const form = byId("autoscale-form");
  if (document.activeElement?.closest("#autoscale-form") !== form) {
    byId("as-enabled").value = String(asData.policy.enabled);
    byId("as-mode").value = asData.policy.mode;
    byId("as-min").value = asData.policy.min_replicas;
    byId("as-max").value = asData.policy.max_replicas;
    byId("as-rps").value = asData.policy.target_rps;
    byId("as-p95").value = asData.policy.target_p95_ms;
    byId("as-cooldown").value = asData.policy.cooldown_seconds;
  }
  byId("as-actions").hidden = session?.role !== "editor";
  const b = asData.slo_budget;
  byId("slo-budget").replaceChildren(
    kvRow("Target Availability", `${(b.target_availability * 100).toFixed(2)}%`),
    kvRow("Total Requests", b.total_requests),
    kvRow("Failed Requests", b.failed_requests),
    kvRow("Budget Remaining", `${Math.round(b.budget_remaining_ratio * 100)}%`),
  );
  byId("as-decisions").replaceChildren(
    ...(asData.decisions.length ? asData.decisions.map((d) =>
      makeTimelineItem(d.decided_at, `${d.mode} · ${d.previous_replicas}→${d.target_replicas} replicas · obs=${d.observed_rps.toFixed(1)} pred=${d.predicted_rps.toFixed(1)} RPS · ${d.reason}`)
    ) : [makeTimelineItem("", "No scaling evaluations recorded yet.")])
  );
}

function renderEnvVars(items, current) {
  byId("env-form").hidden = current.role !== "editor";
  byId("env-list").replaceChildren(
    ...(items.length ? items.map((item) => {
      let btn = null;
      if (current.role === "editor") {
        btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn-danger btn-sm";
        btn.textContent = "Delete";
        btn.addEventListener("click", async () => {
          try {
            await request(current, pathForProject() + "/env/" + encodeURIComponent(item.key), { method: "DELETE" });
            watchProject();
          } catch (error) {
            report(current, error);
          }
        });
      }
      return makeTimelineItem(item.updated_at, `${item.key}=${item.value} (${item.is_secret ? "secret" : "plain"} v${item.version})`, btn);
    }) : [makeTimelineItem("", "No environment variables configured.")])
  );
}

function renderObservability(metricsText, traces) {
  const parsed = {};
  for (const line of metricsText.split("\n")) {
    if (!line || line.startsWith("#")) continue;
    const parts = line.trim().split(/\s+/);
    if (parts.length === 2) parsed[parts[0]] = parts[1];
  }
  byId("metrics-cards").replaceChildren(
    kpiCard("API Requests", parsed.stratos_api_requests_total ?? "0"),
    kpiCard("4xx Errors", parsed['stratos_api_errors_total{class="4xx"}'] ?? "0"),
    kpiCard("5xx Errors", parsed['stratos_api_errors_total{class="5xx"}'] ?? "0"),
    kpiCard("Deploys Submitted", parsed.stratos_deployments_submitted_total ?? "0"),
    kpiCard("Rollbacks", parsed.stratos_rollbacks_triggered_total ?? "0"),
    kpiCard("DB Ready", parsed.stratos_db_ready === "1" ? "UP" : "DOWN"),
  );
  byId("trace-list").replaceChildren(
    ...(traces.length ? traces.map((s) =>
      makeTimelineItem(s.recorded_at, `${s.span_name} [${s.status}] ${s.duration_ms}ms · trace=${s.trace_id}`)
    ) : [makeTimelineItem("", "No trace spans recorded yet.")])
  );
}

function watchProject() {
  const current = session;
  watch?.abort();
  const active = new AbortController();
  watch = active;
  historySelect.replaceChildren();
  eventsList.replaceChildren();
  incidentsList.replaceChildren();
  byId("artifact").textContent = "";

  const project = current.projects.get(projectsSelect.value);
  byId("deploy-card").hidden = !project || current.role !== "editor";
  byId("project-title").textContent = project?.slug ?? "Platform Overview";
  byId("project-spec").textContent = project
    ? `${project.spec.replicas} replicas · ${project.spec.cpu_millis} mCPU · ${project.spec.memory_mib} MiB per replica · v${project.resource_version}`
    : "Create a project to begin deploying.";
  if (!project) {
    async function refreshClusterOnly() {
      try {
        const [ovRes, nodesRes, metricsText, tracesRes] = await Promise.all([
          request(current, "/api/v1/overview", { signal: active.signal }),
          request(current, "/api/v1/nodes", { signal: active.signal }),
          request(current, "/metrics", { signal: active.signal, rawText: true }),
          request(current, "/api/v1/observability/traces", { signal: active.signal }),
        ]);
        if (active.signal.aborted) return;
        setHealthPill("API Ready", true);
        renderOverview(ovRes.data, null, []);
        renderTopology({}, nodesRes.data);
        renderObservability(metricsText, tracesRes.data);
        byId("live-status").textContent = "Live · " + new Date().toLocaleTimeString();
      } catch (error) {
        report(current, error);
      } finally {
        if (!active.signal.aborted) {
          setTimeout(() => { if (!active.signal.aborted) void refreshClusterOnly(); }, 1500);
        }
      }
    }
    void refreshClusterOnly();
    return;
  }

  const path = pathForProject() + "/deployments";
  let cursor = 0;
  let shown = "";

  async function refresh() {
    try {
      const [projRes, ovRes, nodesRes, topoRes, relRes, incRes, asRes, envRes, metricsText, tracesRes] = await Promise.all([
        request(current, pathForProject(), { signal: active.signal }),
        request(current, "/api/v1/overview", { signal: active.signal }),
        request(current, "/api/v1/nodes", { signal: active.signal }),
        request(current, pathForProject() + "/topology", { signal: active.signal }),
        request(current, path, { signal: active.signal }),
        request(current, pathForProject() + "/incidents", { signal: active.signal }),
        request(current, pathForProject() + "/autoscale", { signal: active.signal }),
        request(current, pathForProject() + "/env", { signal: active.signal }),
        request(current, "/metrics", { signal: active.signal, rawText: true }),
        request(current, "/api/v1/observability/traces", { signal: active.signal }),
      ]);
      if (active.signal.aborted) return;
      current.projects.set(project.id, projRes.data);
      activeEtag = projRes.headers.get("ETag") ?? `"${projRes.data.resource_version}"`;
      byId("project-spec").textContent = `${projRes.data.spec.replicas} replicas · ${projRes.data.spec.cpu_millis} mCPU · ${projRes.data.spec.memory_mib} MiB per replica · v${projRes.data.resource_version}`;

      const releases = relRes.data;
      const selected = historySelect.value;
      historySelect.replaceChildren(...releases.map((release) =>
        new Option(`${release.state} · ${release.commit.slice(0, 12)} · ${new Date(release.created_at).toLocaleString()}`, release.id)));
      if (releases.some((release) => release.id === selected)) historySelect.value = selected;
      const release = releases.find((item) => item.id === historySelect.value);

      byId("canary-controls").hidden = !(release?.canary && current.role === "editor");

      incidentsList.replaceChildren(
        ...(incRes.data.length ? incRes.data.map((item) => {
          let btn = null;
          if (item.status === "open" && current.role === "editor") {
            btn = document.createElement("button");
            btn.type = "button";
            btn.className = "btn-secondary btn-sm";
            btn.textContent = "Resolve";
            btn.addEventListener("click", async () => {
              try {
                await request(current, `${pathForProject()}/incidents/${item.id}/resolve`, { method: "POST" });
                watchProject();
              } catch (error) {
                report(current, error);
              }
            });
          }
          return makeTimelineItem(item.opened_at, `${item.status} · ${item.category} · ${item.summary}`, btn);
        }) : [makeTimelineItem("", "No incidents recorded.")])
      );

      renderOverview(ovRes.data, projRes.data, incRes.data);
      renderTopology(topoRes.data, nodesRes.data);
      renderAutoscale(asRes.data);
      renderEnvVars(envRes.data, current);
      renderObservability(metricsText, tracesRes.data);

      if (shown !== historySelect.value) {
        shown = historySelect.value;
        cursor = 0;
        eventsList.replaceChildren();
      }
      byId("artifact").textContent = release?.image ?? "No image published yet.";
      if (!release) {
        renderProvenance(null);
        return;
      }
      const [evRes, provRes] = await Promise.all([
        request(current, `${path}/${release.id}/events?after=${cursor}`, { signal: active.signal }),
        request(current, `${path}/${release.id}/provenance`, { signal: active.signal }),
      ]);
      if (active.signal.aborted || historySelect.value !== release.id) return;
      renderProvenance(provRes.data);
      for (const item of evRes.data) {
        eventsList.prepend(makeTimelineItem(item.created_at, `${item.state} · ${item.reason}`));
        cursor = item.sequence;
      }
      while (eventsList.children.length > 200) eventsList.lastElementChild.remove();
      setHealthPill("API Ready", true);
      byId("live-status").textContent = "Live · " + new Date().toLocaleTimeString();
    } catch (error) {
      report(current, error);
    } finally {
      if (!active.signal.aborted) {
        setTimeout(() => { if (!active.signal.aborted) void refresh(); }, 1500);
      }
    }
  }
  void refresh();
}

connectForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const field = byId("token");
  const current = { token: field.value.trim(), abort: new AbortController(), projects: new Map(), cursor: "" };
  disconnect();
  session = current;
  field.value = "";
  connectForm.querySelector("button").disabled = true;
  try {
    await loadProjects(current);
    if (session !== current) return;
    connectCard.hidden = true;
    workspace.hidden = false;
    byId("disconnect").hidden = false;
    statusLine.textContent = "Connected";
    watchProject();
  } catch (error) {
    report(current, error);
  } finally {
    connectForm.querySelector("button").disabled = false;
  }
});

projectsSelect.addEventListener("change", watchProject);
byId("disconnect").addEventListener("click", disconnect);
moreBtn.addEventListener("click", () => {
  const current = session;
  loadProjects(current).catch((error) => report(current, error));
});

byId("create-project").addEventListener("submit", async (e) => {
  e.preventDefault();
  const current = session;
  try {
    const res = await request(current, base, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        slug: byId("new-slug").value.trim(),
        spec: {
          replicas: Number(byId("new-replicas").value),
          cpu_millis: Number(byId("new-cpu").value),
          memory_mib: Number(byId("new-mem").value),
        },
      }),
    });
    current.projects.set(res.data.id, res.data);
    const opt = new Option(res.data.slug, res.data.id);
    projectsSelect.add(opt);
    projectsSelect.value = res.data.id;
    byId("new-slug").value = "";
    watchProject();
  } catch (error) {
    report(current, error);
  }
});

byId("edit-spec").addEventListener("submit", async (e) => {
  e.preventDefault();
  const current = session;
  try {
    await request(current, pathForProject() + "/spec", {
      method: "PUT",
      headers: { "Content-Type": "application/json", "If-Match": activeEtag },
      body: JSON.stringify({
        replicas: Number(byId("spec-replicas").value),
        cpu_millis: Number(byId("spec-cpu").value),
        memory_mib: Number(byId("spec-mem").value),
      }),
    });
    watchProject();
  } catch (error) {
    report(current, error);
  }
});

deployForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const current = session;
  const path = pathForProject() + "/deploy";
  const commit = byId("commit");
  const strategy = byId("strategy").value;
  const value = commit.value.trim();
  const payload = { commit: value };
  if (strategy === "rolling") {
    payload.rolling = { max_surge: 1, max_unavailable: 0, min_ready_seconds: 2, timeout_seconds: 180, drain_grace_seconds: 1 };
  } else if (strategy === "canary") {
    payload.canary = { baseline_weight: 90, candidate_weight: 10, sample_size: 20, max_error_rate: 0.05 };
  }
  if (!pendingDeploy || pendingDeploy.path !== path || pendingDeploy.commit !== value || pendingDeploy.strategy !== strategy) {
    pendingDeploy = { path, commit: value, strategy, key: crypto.randomUUID() };
  }
  const button = deployForm.querySelector("button");
  button.disabled = true;
  try {
    const res = await request(current, path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "Idempotency-Key": pendingDeploy.key },
      body: JSON.stringify(payload),
    });
    if (session !== current) return;
    pendingDeploy = undefined;
    if (pathForProject() + "/deploy" === path && commit.value.trim() === value) commit.value = "";
    byId("live-status").textContent = `Accepted ${res.data.id.slice(0, 8)}`;
    watchProject();
  } catch (error) {
    report(current, error);
  } finally {
    button.disabled = false;
  }
});

byId("btn-bg-rollback").addEventListener("click", async () => {
  const current = session;
  const depId = historySelect.value;
  if (!depId) return;
  try {
    await request(current, pathForProject() + "/rollback", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ expected_active_deployment_id: depId }),
    });
    watchProject();
  } catch (error) {
    report(current, error);
  }
});

document.querySelectorAll("[data-canary]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const current = session;
    const depId = historySelect.value;
    if (!depId) return;
    try {
      await request(current, `${pathForProject()}/deployments/${depId}/canary/${btn.dataset.canary}`, { method: "POST" });
      watchProject();
    } catch (error) {
      report(current, error);
    }
  });
});

byId("autoscale-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const current = session;
  try {
    await request(current, pathForProject() + "/autoscale", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        enabled: byId("as-enabled").value === "true",
        mode: byId("as-mode").value,
        min_replicas: Number(byId("as-min").value),
        max_replicas: Number(byId("as-max").value),
        target_rps: Number(byId("as-rps").value),
        target_p95_ms: Number(byId("as-p95").value),
        cooldown_seconds: Number(byId("as-cooldown").value),
      }),
    });
    watchProject();
  } catch (error) {
    report(current, error);
  }
});

byId("btn-as-eval").addEventListener("click", async () => {
  const current = session;
  try {
    const rpsHistory = byId("as-eval-series").value.split(",").map((v) => Number(v.trim())).filter((v) => Number.isFinite(v) && v >= 0);
    await request(current, pathForProject() + "/autoscale/evaluate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        rps_history: rpsHistory.length ? rpsHistory : [30, 55, 95],
        p95_latency_ms: Number(byId("as-eval-p95").value),
        requests: Number(byId("as-eval-req").value),
        errors: Number(byId("as-eval-err").value),
      }),
    });
    watchProject();
  } catch (error) {
    report(current, error);
  }
});

byId("env-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const current = session;
  try {
    await request(current, pathForProject() + "/env", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        key: byId("env-key").value.trim(),
        value: byId("env-val").value,
        is_secret: byId("env-secret").checked,
      }),
    });
    byId("env-key").value = "";
    byId("env-val").value = "";
    byId("env-secret").checked = false;
    watchProject();
  } catch (error) {
    report(current, error);
  }
});
