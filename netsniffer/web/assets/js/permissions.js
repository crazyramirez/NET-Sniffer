// macOS permissions sheet: shown at launch when Local Network / Notifications / Location aren't granted.
// Status is re-checked live (polling + window focus), so cards flip to "granted" the moment the
// user enables the switch in System Settings and comes back.
import { api } from "./api.js";
import { showError } from "./common.js";
import { t } from "./i18n.js";
import { S } from "./store.js";
import { html, ico, openModal } from "./ui.js";

const POLL_MS = 2000;
let sheet = null; // { el, close, paint } while open

// Local Network is required; the rest are recommended and can be skipped ("not now" is remembered)
const ITEMS = [
  { key: "local_network", icon: "radar", required: true },
  { key: "notifications", icon: "bell", required: false, skip: "perm_notify_skip", btn: "bell" },
  { key: "location", icon: "wifi", required: false, skip: "perm_location_skip", btn: "wifi" },
];
const PREFIX = { local_network: "ln", notifications: "nt", location: "loc" };
const ITEM = Object.fromEntries(ITEMS.map((it) => [it.key, it]));

export async function fetchPermissions() {
  try { S.perms = await api("/system/permissions"); } catch { S.perms = { applicable: false }; }
  return S.perms;
}

const granted = (p, k) => p?.[k] === "granted";
const wanted = (p, it) => !granted(p, it.key) && p[it.key] !== "unknown" && !S.settings[it.skip]
  && (it.key !== "notifications" || S.settings.notify_enabled);
const needsSheet = (p) => p?.applicable && (!granted(p, "local_network") || (p.app_location && p.app_location !== "ok")
  || ITEMS.some((it) => !it.required && wanted(p, it)));

/** At launch: open the sheet only if something is missing. Resolves when it's closed (or not needed). */
export async function checkPermissions(opts) {
  const p = await fetchPermissions();
  return needsSheet(p) ? openPermissions(opts) : null;
}

/** Open the sheet (from launch, Settings or the "fix" action of a scan error). */
export function openPermissions({ onGranted } = {}) {
  if (sheet) return sheet.done;
  let resolve, timer;
  const asked = new Set(); // permissions already requested from macOS in this sheet
  const done = new Promise((r) => (resolve = r));
  const wasLan = granted(S.perms, "local_network");

  const card = (it) => {
    const p = S.perms || {}, st = p[it.key], ok = st === "granted", pre = PREFIX[it.key];
    const skipped = it.skip && S.settings[it.skip] && !ok;
    let actions = "";
    if (!ok && it.key === "local_network") {
      actions = html`<button class="btn grad" data-open="${it.key}">${ico("external")} ${t("perm.open")}</button>`;
    } else if (!ok) {
      // first ask macOS (system prompt); once it's been decided, only System Settings can change it
      actions = asked.has(it.key)
        ? html`<button class="btn primary" data-open="${it.key}">${ico("external")} ${t("perm.open")}</button>`
        : html`<button class="btn primary" data-request="${it.key}">${ico(it.btn)} ${t("perm.enable")}</button>`;
      if (!skipped) actions = html`${actions}<button class="btn ghost" data-skip="${it.key}">${t("perm.not_now")}</button>`;
    }
    return html`<div class="perm-card ${ok ? "ok" : ""} ${it.required ? "req" : ""}" data-perm="${it.key}">
      <div class="perm-top">
        <span class="perm-ico">${ico(ok ? "check" : it.icon)}</span>
        <div class="perm-txt">
          <div class="perm-t">${t(`perm.${pre}_t`)} <span class="badge ${it.required ? "accent" : "info"}">${t(it.required ? "perm.required" : "perm.recommended")}</span></div>
          <div class="perm-d">${t(`perm.${pre}_d`)}</div>
        </div>
        <span class="perm-state ${ok ? "ok" : st === "unknown" ? "" : "pending"}">${ok ? html`${ico("checkCircle")} ${t("perm.granted")}` : st === "unknown" ? t("perm.checking") : html`<i></i> ${t("perm.pending")}`}</span>
      </div>
      ${!ok && it.key === "local_network" ? html`
        <div class="perm-guide">
          <div class="perm-mock" aria-hidden="true">
            <div class="perm-mock-h">${ico("lock")} ${t("perm.mock_pane")}</div>
            <div class="perm-mock-row"><span class="brand-logo">${ico("logo")}</span><b>NET Sniffer</b><span class="perm-toggle"><span></span></span></div>
          </div>
          <ol class="perm-steps">
            <li><span>1</span>${t("perm.ln_s1")}</li>
            <li><span>2</span>${t("perm.ln_s2")}</li>
            <li><span>3</span>${t("perm.ln_s3")}</li>
          </ol>
        </div>
        <div class="perm-hint">${ico("info")} ${t("perm.ln_prompt")}</div>` : ""}
      ${!ok && !it.required ? html`<div class="perm-hint">${ico("info")} ${t(`perm.${pre}_prompt`)}</div>` : ""}
      ${actions ? html`<div class="perm-actions">${actions}</div>` : ""}
    </div>`;
  };

  const body = () => {
    const p = S.perms || {};
    const n = ITEMS.filter((it) => granted(p, it.key)).length;
    const all = n === ITEMS.length;
    return html`<div class="perm-hero ${all ? "ok" : ""}">
        <div class="perm-orb"><i></i><i></i><span>${ico(all ? "check" : "shieldCheck")}</span></div>
        <h2>${t(all ? "perm.done_t" : "perm.title")}</h2>
        <p class="muted">${t(all ? "perm.done_d" : "perm.subtitle")}</p>
        <div class="perm-progress" role="progressbar" aria-valuemin="0" aria-valuemax="${ITEMS.length}" aria-valuenow="${n}">
          ${ITEMS.map((it) => html`<span class="${granted(p, it.key) ? "on" : ""}"></span>`)}<em>${t("perm.progress", { done: n, total: ITEMS.length })}</em></div>
      </div>
      ${p.app_location && p.app_location !== "ok" ? html`<div class="banner warn perm-move"><div class="b-ico">${ico("alert")}</div>
        <div class="b-txt"><div class="b-t">${t("perm.move_t")}</div><div class="b-d">${t("perm.move_d")}</div></div></div>` : ""}
      <div class="perm-list">${ITEMS.map(card)}</div>`;
  };

  const footer = () => {
    const lan = granted(S.perms, "local_network");
    return html`<span class="perm-private">${ico("lock")} ${t("perm.private")}</span>
      <button class="btn ${lan ? "grad lg" : "ghost"}" data-finish>${lan ? html`${ico("radar")} ${t("perm.continue")}` : t("perm.later")}</button>`;
  };

  const paint = () => {
    if (!sheet) return;
    sheet.el.querySelector(".modal-b").innerHTML = body();
    sheet.el.querySelector(".modal-f").innerHTML = footer();
  };

  const refresh = async () => {
    const before = S.perms;
    await fetchPermissions();
    if (!S.perms.applicable) return finish();
    if (JSON.stringify(before) !== JSON.stringify(S.perms)) {
      paint();
      if (!granted(before, "local_network") && granted(S.perms, "local_network")) {
        sheet.el.querySelector('[data-perm="local_network"]')?.classList.add("just");
        onGranted?.();
      }
    }
  };

  const act = async (name, action, btn) => {
    btn.disabled = true;
    btn.insertAdjacentHTML("afterbegin", '<span class="spinner"></span>');
    try {
      S.perms = { applicable: true, ...(await api(`/system/permissions/${name}`, { method: "POST", body: { action } })) };
      if (action === "request") asked.add(name);
    } catch (e) { showError(e); }
    paint();
  };

  const finish = () => sheet?.close();

  const onFocus = () => refresh();
  const m = openModal({
    wide: true, body: body(), footer: footer(),
    onClose: () => {
      clearInterval(timer); window.removeEventListener("focus", onFocus);
      const lanNow = granted(S.perms, "local_network");
      sheet = null; resolve({ granted: lanNow, changed: lanNow !== wasLan });
    },
    onMount: (el) => {
      el.classList.add("perm-sheet");
      el.addEventListener("click", async (e) => {
        const b = e.target.closest("button"); if (!b || !el.contains(b)) return;
        if (b.dataset.open) return act(b.dataset.open, "open", b);
        if (b.dataset.request) return act(b.dataset.request, "request", b);
        if (b.dataset.skip) {
          const key = ITEM[b.dataset.skip].skip;
          S.settings[key] = true; paint();
          api("/settings", { method: "PUT", body: { [key]: true } }).catch(() => {});
          return;
        }
        if ("finish" in b.dataset) finish();
      });
    },
  });
  sheet = { el: m.el, close: m.close, done };
  timer = setInterval(() => { if (document.visibilityState === "visible") refresh(); }, POLL_MS);
  window.addEventListener("focus", onFocus);
  return done;
}
