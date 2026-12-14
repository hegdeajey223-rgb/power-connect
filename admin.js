const loginPanel = document.getElementById("loginPanel");
const adminContent = document.getElementById("adminContent");
const loginForm = document.getElementById("loginForm");
const loginError = document.getElementById("loginError");
const logoutButton = document.getElementById("logoutButton");
const adminToast = document.getElementById("adminToast");

async function requestApi(path, options = {}) {
  const response = await fetch(path, {
    credentials: "same-origin",
    ...options,
    headers: {
      ...(options.body instanceof FormData ? {} : { "Content-Type": "application/json" }),
      ...(options.headers || {}),
    },
  });
  const result = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(result.error || `Request failed (${response.status}).`);
  return result;
}

function showToast(message) {
  adminToast.textContent = message;
  adminToast.classList.add("show");
  setTimeout(() => adminToast.classList.remove("show"), 3500);
}

function showSignedIn(signedIn) {
  loginPanel.classList.toggle("hidden", signedIn);
  adminContent.classList.toggle("hidden", !signedIn);
  logoutButton.classList.toggle("hidden", !signedIn);
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
}

function formatTime(value) {
  if (!value) return "Not set";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? "Not set" : parsed.toLocaleString();
}

function dateTimeLocal(value) {
  if (!value) return "";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "";
  return new Date(parsed.getTime() - parsed.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

function makeOptions(transformers, selected = "") {
  const defaultOption = '<option value="">Select transformer</option>';
  return defaultOption + transformers.map((item) =>
    `<option value="${escapeHtml(item.transformer_id)}" ${item.transformer_id === selected ? "selected" : ""}>${escapeHtml(item.transformer_id)} · ${escapeHtml(item.area)}</option>`,
  ).join("");
}

function renderOverview(data) {
  const notificationStatus = document.getElementById("notificationStatus");
  notificationStatus.textContent = data.whatsapp_settings_present
    ? data.whatsapp_configured
      ? "WhatsApp Cloud API settings present — template messages will be attempted"
      : "WhatsApp settings incomplete — check the Cloud API configuration"
    : data.sms_settings_present
      ? data.sms_configured
        ? "Fast2SMS settings present — SMS requests will be attempted"
        : "Fast2SMS settings incomplete — check the DLT configuration"
      : "Notifications are in demo mode — configure WhatsApp or Fast2SMS";
  document.getElementById("transformerCount").textContent = data.transformers.length;
  document.getElementById("houseCount").textContent = data.houses.length;
  document.getElementById("outageCount").textContent = data.outages.filter((item) => item.status !== "resolved").length;
  document.getElementById("reportCount").textContent = data.reports.filter((item) => item.review_status === "pending").length;

  const transformerSelect = document.getElementById("houseTransformer");
  transformerSelect.innerHTML = makeOptions(data.transformers);
  transformerSelect.disabled = data.transformers.length === 0;

  const transformerTable = document.getElementById("transformerTable");
  transformerTable.innerHTML = data.transformers.length
    ? data.transformers.map((item) => `<tr><td><strong>${escapeHtml(item.transformer_id)}</strong></td><td>${escapeHtml(item.area)}</td><td>${item.house_count}</td></tr>`).join("")
    : '<tr><td colspan="3" class="empty-state">No transformers yet. Add one above.</td></tr>';

  const houseTable = document.getElementById("houseTable");
  houseTable.innerHTML = data.houses.length
    ? data.houses.map((house) => `<tr>
        <td><strong>${escapeHtml(house.house_id)}</strong><small>Consumer ${escapeHtml(house.consumer_id)}</small></td>
        <td>${escapeHtml(house.transformer_id)} · ${escapeHtml(house.line_group)}</td>
        <td><span class="table-status ${house.supply_status === "off" ? "investigating" : "resolved-status"}">${house.supply_status.toUpperCase()}</span></td>
        <td>${escapeHtml(house.registered_mobile)}</td>
        <td><button class="small-action" data-house="${escapeHtml(house.house_id)}" data-power="${house.supply_status === "off" ? "on" : "off"}">${house.supply_status === "off" ? "Mark ON" : "Mark OFF"}</button></td>
      </tr>`).join("")
    : '<tr><td colspan="5" class="empty-state">No houses registered yet.</td></tr>';

  const outageTable = document.getElementById("outageAdminTable");
  const incidents = data.outages.filter((item) => item.status !== "resolved");
  outageTable.innerHTML = incidents.length
    ? incidents.map((incident) => `<tr>
        <td><strong>${escapeHtml(incident.area)}</strong><small>${escapeHtml(incident.transformer_id || "Transformer pending")} · ${escapeHtml(incident.line_group || "Line pending")}</small></td>
        <td><select class="status-select" data-status="${incident.id}">
          <option value="detected" ${incident.status === "detected" ? "selected" : ""}>Detected</option>
          <option value="investigating" ${incident.status === "investigating" ? "selected" : ""}>Investigating</option>
          <option value="crew_dispatched" ${incident.status === "crew_dispatched" ? "selected" : ""}>Crew dispatched</option>
        </select></td>
        <td>${incident.affected_count || incident.report_count || 0}</td>
        <td>${incident.report_count} reports · ${incident.confirmation_count} confirmations</td>
        <td><input class="eta-input" type="datetime-local" data-eta="${incident.id}" value="${dateTimeLocal(incident.estimated_restore)}" /></td>
        <td class="action-cell">
          <select class="incident-transformer" data-transformer="${incident.id}">${makeOptions(data.transformers, incident.transformer_id || "")}</select>
          <input class="line-input" data-line="${incident.id}" value="${escapeHtml(incident.line_group || "")}" placeholder="Line/group" />
          <button class="small-action" data-save-incident="${incident.id}">Save</button>
          <button class="small-action success-action" data-resolve="${incident.id}">Restore</button>
        </td>
      </tr>`).join("")
    : '<tr><td colspan="6" class="empty-state">No active outages.</td></tr>';

  const reportTable = document.getElementById("reportAdminTable");
  reportTable.innerHTML = data.reports.length
    ? data.reports.map((report) => `<tr>
        <td>#${report.id} · ${escapeHtml(report.area)}<small>${formatTime(report.created_at)}</small></td>
        <td><strong>Anonymous resident</strong><small>Contact not retained</small></td>
        <td>${escapeHtml(report.issue_type)} · ${report.affected_houses} homes<small>Personal details discarded after submission</small></td>
        <td>Not retained</td>
        <td><span class="table-status ${report.review_status === "pending" ? "investigating" : report.review_status === "reviewed" ? "resolved-status" : "assessing"}">${escapeHtml(report.review_status)}</span>
          ${report.review_status === "pending" ? `<button class="small-action" data-review="${report.id}" data-review-status="reviewed">Review</button><button class="small-action danger-action" data-review="${report.id}" data-review-status="rejected">Reject</button>` : ""}
          <button class="small-action danger-action" data-delete-report="${report.id}">Delete report</button>
        </td>
      </tr>`).join("")
    : '<tr><td colspan="5" class="empty-state">No resident reports have been submitted.</td></tr>';

  const notificationTable = document.getElementById("notificationTable");
  notificationTable.innerHTML = data.notifications.length
    ? data.notifications.map((event) => `<tr><td>${event.notification_type === "outage" ? "Outage detected" : "Restoration"}</td><td>#${event.outage_id}</td><td>${escapeHtml(event.house_id)}</td><td>${escapeHtml(event.channel)}</td><td>${escapeHtml(event.delivery_status)}</td><td>${formatTime(event.created_at)}</td></tr>`).join("")
    : '<tr><td colspan="6" class="empty-state">No notification events yet.</td></tr>';
}

async function loadOverview() {
  const data = await requestApi("/api/admin/overview");
  showSignedIn(true);
  renderOverview(data);
}

loginForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  loginError.textContent = "";
  const formData = new FormData(loginForm);
  try {
    await requestApi("/api/admin/login", {
      method: "POST",
      body: JSON.stringify({ username: formData.get("username"), password: formData.get("password") }),
    });
    loginForm.reset();
    await loadOverview();
  } catch (error) {
    loginError.textContent = error.message;
  }
});

logoutButton.addEventListener("click", async () => {
  try {
    await requestApi("/api/admin/logout", { method: "POST", body: "{}" });
    showSignedIn(false);
  } catch (error) {
    showToast(error.message);
  }
});

document.getElementById("transformerForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const fields = Object.fromEntries(new FormData(form));
  try {
    await requestApi("/api/admin/transformers", { method: "POST", body: JSON.stringify(fields) });
    form.reset();
    await loadOverview();
    showToast("Transformer added.");
  } catch (error) {
    showToast(error.message);
  }
});

document.getElementById("houseForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const fields = Object.fromEntries(new FormData(form));
  try {
    await requestApi("/api/admin/houses", { method: "POST", body: JSON.stringify(fields) });
    form.reset();
    await loadOverview();
    showToast("House registered.");
  } catch (error) {
    showToast(error.message);
  }
});

document.getElementById("refreshButton").addEventListener("click", async () => {
  try {
    await loadOverview();
    showToast("Records refreshed.");
  } catch (error) {
    showToast(error.message);
  }
});

document.addEventListener("click", async (event) => {
  const target = event.target;
  if (!(target instanceof HTMLElement)) return;
  try {
    if (target.dataset.house) {
      await requestApi(`/api/admin/houses/${encodeURIComponent(target.dataset.house)}/status`, {
        method: "PATCH",
        body: JSON.stringify({ supply_status: target.dataset.power }),
      });
      await loadOverview();
      showToast(`House power marked ${target.dataset.power.toUpperCase()}.`);
    }
    if (target.dataset.saveIncident) {
      const id = target.dataset.saveIncident;
      const status = document.querySelector(`[data-status="${id}"]`).value;
      const transformerId = document.querySelector(`[data-transformer="${id}"]`).value;
      const lineGroup = document.querySelector(`[data-line="${id}"]`).value.trim();
      const eta = document.querySelector(`[data-eta="${id}"]`).value;
      const etaIso = eta ? new Date(eta).toISOString() : null;
      await requestApi(`/api/admin/outages/${id}`, {
        method: "PATCH",
        body: JSON.stringify({
          status,
          transformer_id: transformerId,
          line_group: lineGroup,
          estimated_restore: etaIso,
        }),
      });
      await loadOverview();
      showToast("Outage updated.");
    }
    if (target.dataset.resolve) {
      if (!confirm("Mark this outage resolved and record restoration notices for affected houses?")) return;
      const result = await requestApi(`/api/admin/outages/${target.dataset.resolve}/resolve`, {
        method: "POST",
        body: "{}",
      });
      await loadOverview();
      showToast(`Resolved. ${result.notifications} restoration notification event(s) recorded.`);
    }
    if (target.dataset.review) {
      await requestApi(`/api/admin/reports/${target.dataset.review}`, {
        method: "PATCH",
        body: JSON.stringify({ review_status: target.dataset.reviewStatus }),
      });
      await loadOverview();
      showToast(`Report ${target.dataset.reviewStatus}.`);
    }
    if (target.dataset.deleteReport) {
      if (!confirm("Permanently delete this report? Its outage tracking record will remain.")) return;
      await requestApi(`/api/admin/reports/${target.dataset.deleteReport}`, { method: "DELETE" });
      await loadOverview();
      showToast("Report deleted. Outage tracking was kept.");
    }
  } catch (error) {
    showToast(error.message);
  }
});

loadOverview().catch((error) => {
  if (error.message.includes("Admin sign-in")) {
    showSignedIn(false);
  } else {
    showSignedIn(false);
    loginError.textContent = error.message;
  }
});
