const sidebar = document.getElementById("sidebar");
const menuButton = document.getElementById("menuButton");
const reportModal = document.getElementById("reportModal");
const reportButton = document.getElementById("reportButton");
const closeModal = document.getElementById("closeModal");
const reportForm = document.getElementById("reportForm");
const toast = document.getElementById("toast");
const transformerSelect = document.getElementById("reportTransformer");
const lineSelect = document.getElementById("reportLine");
const houseIdentifierInput = document.getElementById("reportHouseIdentifier");
const supplyStatusSelect = document.getElementById("reportSupplyStatus");
const areaInput = document.getElementById("reportArea");
const issueSelect = document.getElementById("reportIssue");
const failureTimeInput = document.getElementById("reportTime");
const reportSubmitButton = reportForm.querySelector('button[type="submit"]');
let latestDashboard = null;
let showHistory = false;

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
}

function formatTime(value) {
  if (!value) return "Pending update";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? "Pending update" : parsed.toLocaleString();
}

function setToast(title, message, isError = false) {
  toast.querySelector("strong").textContent = title;
  toast.querySelector("p").textContent = message;
  toast.classList.toggle("toast-error", isError);
  toast.classList.add("show");
  setTimeout(() => toast.classList.remove("show"), 4200);
}

function openReportModal() {
  reportModal.classList.add("open");
  reportModal.setAttribute("aria-hidden", "false");
  document.body.style.overflow = "hidden";
  const firstInput = reportModal.querySelector("input");
  if (firstInput) setTimeout(() => firstInput.focus(), 100);
}

function closeReportModal() {
  reportModal.classList.remove("open");
  reportModal.setAttribute("aria-hidden", "true");
  document.body.style.overflow = "";
}

function updateReportRequirements() {
  const isOutageReport = supplyStatusSelect.value === "off";
  houseIdentifierInput.required = !isOutageReport;
  areaInput.required = isOutageReport && !houseIdentifierInput.value.trim();
  issueSelect.required = isOutageReport;
  failureTimeInput.required = isOutageReport;
  reportSubmitButton.textContent = isOutageReport ? "Submit outage report" : "Update power status";
}

function statusLabel(status) {
  return ({
    detected: "Detected",
    investigating: "Investigating",
    crew_dispatched: "Crew dispatched",
    resolved: "Resolved",
  })[status] || "Detected";
}

function statusClass(status) {
  return ({
    detected: "investigating",
    investigating: "investigating",
    crew_dispatched: "crew",
    resolved: "resolved-status",
  })[status] || "investigating";
}

function renderDashboard(data) {
  latestDashboard = data;
  const summary = data.summary;
  const activeOutages = Number(summary.active_outages || 0);
  document.getElementById("activeOutages").textContent = activeOutages.toLocaleString();
  document.getElementById("homesAffected").textContent = Number(summary.affected_houses || 0).toLocaleString();
  document.getElementById("resolvedToday").textContent = Number(summary.resolved_today || 0).toLocaleString();
  document.getElementById("registeredHomes").textContent = Number(summary.registered_homes || 0).toLocaleString();
  document.getElementById("statusTitle").textContent = activeOutages
    ? `${activeOutages} active outage${activeOutages === 1 ? "" : "s"} in the service area`
    : "Power is stable in the service area";
  document.getElementById("statusDescription").textContent = "Status is based on resident reports and registered house updates.";
  document.getElementById("statusBadge").innerHTML = activeOutages
    ? `<span></span> ${activeOutages} active`
    : "<span></span> No active outage";

  const table = document.getElementById("outageTable");
  const active = data.outages.filter((outage) => outage.status !== "resolved");
  const displayedOutages = showHistory ? data.outages : active;
  document.getElementById("historyButton").textContent = showHistory ? "Show active" : "Show history";
  table.innerHTML = displayedOutages.length ? displayedOutages.map((outage) => `
    <tr>
      <td><strong>${escapeHtml(outage.area)}</strong><small>${escapeHtml(outage.transformer_id || "Transformer pending")} · ${escapeHtml(outage.line_group || "Line pending")}</small></td>
      <td><span class="table-status ${statusClass(outage.status)}">${statusLabel(outage.status)}</span></td>
      <td>${Number(outage.affected_count || 0).toLocaleString()} homes</td>
      <td>${escapeHtml(formatTime(outage.estimated_restore))}</td>
      <td><div class="confirm-count"><span>${Number(outage.confirmation_count || 0)}</span><button class="confirm-button" data-confirm="${outage.id}" aria-label="Confirm this outage">+</button></div></td>
      <td></td>
    </tr>`).join("")
    : '<tr><td colspan="6" class="empty-state">There are no active outage reports right now.</td></tr>';

  const markers = document.getElementById("mapOutages");
  const points = [[18, 30], [68, 23], [44, 60], [78, 70], [25, 77], [52, 40]];
  markers.innerHTML = active.length ? active.slice(0, points.length).map((outage, index) => {
    const [left, top] = points[index];
    return `<span class="live-map-marker ${outage.status === "resolved" ? "resolved" : ""}" style="left:${left}%;top:${top}%">
      <i></i><small>${escapeHtml(outage.area)} · ${Number(outage.affected_count || 0)} homes</small>
    </span>`;
  }).join("") : "<p>No current incidents to display.</p>";

  const recent = document.getElementById("activityList");
  recent.innerHTML = data.activity.length ? data.activity.map((item) => `
    <article class="activity-item">
      <div class="activity-icon ${item.status === "resolved" ? "success" : "alert"}">${item.status === "resolved" ? "✓" : "!"}</div>
      <div><strong>${item.status === "resolved" ? "Power restored" : "Outage reported"}</strong>
        <p>${escapeHtml(item.area)} · ${escapeHtml(item.issue_type)}</p><small>${formatTime(item.created_at)}</small>
      </div>
    </article>`).join("") : '<p class="empty-state">No recent reports yet.</p>';
}

async function loadOptions() {
  const response = await fetch("/api/options");
  if (!response.ok) throw new Error("Unable to load service-area options.");
  const options = await response.json();
  transformerSelect.innerHTML = '<option value="">Not sure / not listed</option>' +
    options.transformers.map((item) =>
      `<option value="${escapeHtml(item.transformer_id)}">${escapeHtml(item.transformer_id)} · ${escapeHtml(item.area)}</option>`,
    ).join("");
  transformerSelect._lineGroups = options.line_groups;
}

transformerSelect.addEventListener("change", () => {
  const transformerId = transformerSelect.value;
  const groups = (transformerSelect._lineGroups || [])
    .filter((item) => item.transformer_id === transformerId);
  lineSelect.innerHTML = '<option value="">Select line/group (optional)</option>' +
    groups.map((item) => `<option value="${escapeHtml(item.line_group)}">${escapeHtml(item.line_group)}</option>`).join("");
  lineSelect.disabled = !transformerId || groups.length === 0;
  if (transformerId && groups.length === 0) {
    lineSelect.innerHTML = '<option value="">No registered line groups</option>';
  }
});

supplyStatusSelect.addEventListener("change", updateReportRequirements);
houseIdentifierInput.addEventListener("input", updateReportRequirements);
updateReportRequirements();

async function loadDashboard() {
  const response = await fetch("/api/dashboard", { cache: "no-store" });
  if (!response.ok) throw new Error("Unable to load outage data.");
  renderDashboard(await response.json());
}

menuButton.addEventListener("click", () => sidebar.classList.toggle("open"));
reportButton.addEventListener("click", openReportModal);
closeModal.addEventListener("click", closeReportModal);
reportModal.addEventListener("click", (event) => {
  if (event.target === reportModal) closeReportModal();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeReportModal();
});

document.querySelectorAll(".nav-item[data-view]").forEach((item) => {
  item.addEventListener("click", () => {
    document.querySelectorAll(".nav-item[data-view]").forEach((nav) => nav.classList.remove("active"));
    item.classList.add("active");
    sidebar.classList.remove("open");
    const view = item.dataset.view;
    if (view === "reports") openReportModal();
    else if (view === "map") document.getElementById("map").scrollIntoView({ behavior: "smooth" });
    else if (view === "notifications") document.getElementById("activityList").scrollIntoView({ behavior: "smooth" });
    else window.scrollTo({ top: 0, behavior: "smooth" });
  });
});

document.getElementById("historyButton").addEventListener("click", () => {
  showHistory = !showHistory;
  if (latestDashboard) renderDashboard(latestDashboard);
});
document.getElementById("viewAllButton").addEventListener("click", () => {
  document.querySelector(".table-panel").scrollIntoView({ behavior: "smooth" });
});
document.getElementById("helpButton").addEventListener("click", () => {
  setToast("PowerConnect PBL demo", "For urgent power issues, contact your local electricity provider directly.");
});

reportForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const submitButton = reportForm.querySelector('button[type="submit"]');
  submitButton.disabled = true;
  submitButton.textContent = "Submitting…";
  const payload = new FormData(reportForm);
  const timeValue = payload.get("time");
  if (timeValue) payload.set("time", new Date(timeValue).toISOString());
  try {
    const response = await fetch("/api/reports", { method: "POST", body: payload });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.error || "Unable to submit your report.");
    closeReportModal();
    reportForm.reset();
    updateReportRequirements();
    lineSelect.innerHTML = '<option value="">Select a transformer first</option>';
    lineSelect.disabled = true;
    await loadDashboard();
    if (result.supply_status === "on") {
      setToast("Power status updated", "The registered home is marked ON. The outage is resolved when no homes remain without power.");
    } else {
      setToast("Report received", "Your anonymous outage report was saved. Personal details and photos were discarded.");
    }
  } catch (error) {
    setToast("Could not submit report", error.message, true);
  } finally {
    submitButton.disabled = false;
    updateReportRequirements();
  }
});

document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-confirm]");
  if (!button) return;
  button.disabled = true;
  try {
    const response = await fetch(`/api/outages/${button.dataset.confirm}/confirm`, { method: "POST" });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.error || "Unable to confirm this outage.");
    await loadDashboard();
    setToast(result.confirmed ? "Confirmation recorded" : "Already confirmed", `${result.confirmation_count} community confirmation(s).`);
  } catch (error) {
    setToast("Unable to confirm", error.message, true);
  } finally {
    button.disabled = false;
  }
});

Promise.all([loadDashboard(), loadOptions()]).catch((error) => {
  document.getElementById("statusTitle").textContent = "Outage information is temporarily unavailable";
  document.getElementById("statusDescription").textContent = error.message;
  document.getElementById("statusBadge").innerHTML = "<span></span> Unavailable";
  document.getElementById("outageTable").innerHTML = `<tr><td colspan="6" class="empty-state">${escapeHtml(error.message)}</td></tr>`;
});
setInterval(() => {
  loadDashboard().catch(() => {
    document.getElementById("statusTitle").textContent = "Outage information is temporarily unavailable";
    document.getElementById("statusDescription").textContent =
      "Live refresh failed. Please reload to check the latest information.";
    document.getElementById("statusBadge").innerHTML = "<span></span> Unavailable";
  });
}, 30000);
