/* VYBE client.
 *
 * Two rules that matter:
 *  1. Nothing is stored on the server. Credentials live in localStorage and are
 *     sent with each request; theme likewise.
 *  2. Rows are reconciled in place. The server pushes a full snapshot on every
 *     poll, so rebuilding the list each time would restart the CSS width
 *     transition and make the progress fill stutter.
 */

const DONE = new Set(["Processing Complete", "File Already Exists"]);
const FAILED = new Set(["Download Failed", "No Link Found", "Search Failed", "Stopped"]);
const THEMES = ["sage", "lilac", "butter", "blush", "slate"];
const STORE = { creds: "vybe.creds", theme: "vybe.theme", format: "vybe.format", qobuz: "vybe.qobuz" };
const FORMAT_NOTES = {
  mp3: "smaller files, plays everywhere.",
  flac: "lossless container — no extra generation loss, larger files. source audio is still whatever YouTube serves (no true lossless master exists there).",
};

const $ = (id) => document.getElementById(id);
const el = {
  link: $("link"), go: $("go"), intake: $("intake"),
  rows: $("rows"), empty: $("empty"), standfirst: $("standfirst"),
  meter: $("meter-fill"), tally: $("tally"), zip: $("zip"),
  settings: $("settings"), openSettings: $("open-settings"),
  clientId: $("client-id"), clientSecret: $("client-secret"),
  swatches: $("swatches"), saveSettings: $("save-settings"),
  formats: $("formats"), formatNote: $("format-note"),
  qobuzEmail: $("qobuz-email"), qobuzPassword: $("qobuz-password"),
  losslessStrict: $("lossless-strict"), qobuzSet: $("qobuz-fieldset"),
};

const views = new Map();
let job = null;
let pollTimer = null;
let polling = false;

/* ------------------------------------------------------------------ storage */

function readCreds() {
  try {
    return JSON.parse(localStorage.getItem(STORE.creds) || "null") || {};
  } catch {
    return {};
  }
}

function writeCreds(creds) {
  localStorage.setItem(STORE.creds, JSON.stringify(creds));
}

function applyTheme(name) {
  const theme = THEMES.includes(name) ? name : "sage";
  document.documentElement.setAttribute("data-theme", theme);
  localStorage.setItem(STORE.theme, theme);
  for (const b of el.swatches.querySelectorAll(".swatch")) {
    b.setAttribute("aria-pressed", String(b.dataset.theme === theme));
  }
}

function readFormat() {
  const v = localStorage.getItem(STORE.format);
  return v === "flac" ? "flac" : "mp3";
}

function applyFormat(name) {
  const fmt = name === "flac" ? "flac" : "mp3";
  localStorage.setItem(STORE.format, fmt);
  for (const b of el.formats.querySelectorAll(".seg")) {
    b.setAttribute("aria-pressed", String(b.dataset.format === fmt));
  }
  if (el.formatNote) {
    const q = readQobuz();
    if (fmt === "flac" && q.email) {
      el.formatNote.textContent = "real lossless from your Qobuz account (matched by ISRC).";
    } else if (fmt === "flac") {
      el.formatNote.textContent = FORMAT_NOTES.flac + " add a Qobuz account below for true lossless.";
    } else {
      el.formatNote.textContent = FORMAT_NOTES[fmt];
    }
  }
  return fmt;
}

function readQobuz() {
  try {
    return JSON.parse(localStorage.getItem(STORE.qobuz) || "null") || {};
  } catch {
    return {};
  }
}

function writeQobuz(q) {
  localStorage.setItem(STORE.qobuz, JSON.stringify(q));
}

/* ------------------------------------------------------------------- render */

function durationOf(ms) {
  const total = Math.round((ms || 0) / 1000);
  if (!total) return "";
  return Math.floor(total / 60) + ":" + String(total % 60).padStart(2, "0");
}

const ARROW = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><path d="M12 4v12M6.5 10.5 12 16l5.5-5.5M5 20h14"/></svg>';

function makeRow() {
  const li = document.createElement("li");
  li.className = "row";
  const idx = document.createElement("span");
  idx.className = "col-idx";
  const len = document.createElement("span");
  len.className = "col-len";
  const name = document.createElement("span");
  name.className = "col-name";
  const artist = document.createElement("span");
  artist.className = "col-artist";
  const act = document.createElement("span");
  act.className = "col-act";
  const btn = document.createElement("button");
  btn.className = "entry";
  btn.type = "button";
  btn.innerHTML = ARROW;
  btn.setAttribute("aria-label", "Download this track");
  act.appendChild(btn);
  li.append(idx, len, name, artist, act);
  return { li, idx, len, name, artist, btn };
}

function pctFor(t) {
  if (typeof t.progress === "number") return Math.max(0, Math.min(100, t.progress));
  return DONE.has(t.status) ? 100 : 0;
}

function paint(view, t) {
  const done = DONE.has(t.status);
  const failed = FAILED.has(t.status);
  const pct = pctFor(t);
  view.li.classList.toggle("is-done", done);
  view.li.classList.toggle("is-failed", failed);
  view.li.style.setProperty("--fill", (done ? 100 : pct) + "%");
  view.name.textContent = t.title || "";
  view.artist.textContent = t.artist || "";
  view.len.textContent = durationOf(t.duration_ms);
  // Lossless provenance matters: a transcoded FLAC is not the same as a real one.
  if (t.trueLossless) {
    view.len.textContent = (view.len.textContent || "") + " ·LL";
  } else if (t.losslessError && (t.status || "").includes("Fail")) {
    view.len.textContent = durationOf(t.duration_ms);
  }
  view.li.title = failed
    ? (t.title || "") + " — " + (t.status || "") + (t.losslessError ? " (" + t.losslessError + ")" : "")
    : (t.title || "") + (t.trueLossless ? " — true lossless" : "");
  view.btn.disabled = false;
}

function render(snap) {
  el.empty.hidden = (snap.tracks || []).length > 0;
  const frag = document.createDocumentFragment();
  const seen = new Set();

  (snap.tracks || []).forEach((t) => {
    const key = t.i;
    seen.add(key);
    let view = views.get(key);
    if (!view) {
      view = makeRow();
      views.set(key, view);
      view.btn.addEventListener("click", () => grabTrack(view, t.i));
    }
    view.idx.textContent = String(t.i + 1);
    paint(view, t);
    frag.appendChild(view.li);
  });

  for (const k of Array.from(views.keys())) if (!seen.has(k)) views.delete(k);
  // A fragment's children are detached, not cloned: always reattach.
  el.rows.replaceChildren(frag);

  const total = (snap.tracks || []).length;
  const done = (snap.tracks || []).filter((t) => DONE.has(t.status)).length;
  const failed = (snap.tracks || []).filter((t) => FAILED.has(t.status)).length;
  el.tally.textContent = failed ? `${done} / ${total} · ${failed} failed` : `${done} / ${total}`;
  el.meter.style.width = (snap.status === "ready"
    ? (total ? Math.round((100 * done) / total) : 0)
    : 0) + "%";
  el.zip.hidden = !(total > 0);

  if (snap.status === "failed") {
    el.standfirst.textContent = snap.error || "could not read that link";
  } else if (snap.status === "reading") {
    el.standfirst.textContent = "reading link…";
  } else if (total) {
    el.standfirst.textContent = total + " track" + (total === 1 ? "" : "s");
  }
}

/* ------------------------------------------------------------------ network */

async function grabTrack(view, index) {
  if (!job) return;
  view.btn.setAttribute("aria-busy", "true");
  try {
    // Fetch to a blob first so a failure surfaces as an error instead of a
    // broken download in the browser's download shelf.
    const res = await fetch(`/api/job/${job}/track/${index}`, { credentials: "omit" });
    if (!res.ok) throw new Error("server could not fetch this track");
    const blob = await res.blob();
    const cd = res.headers.get("Content-Disposition") || "";
    const m = /filename="([^"]+)"/.exec(cd);
    saveBlob(blob, m ? m[1] : "track.mp3");
  } catch (e) {
    el.standfirst.textContent = String(e.message || e);
  } finally {
    view.btn.removeAttribute("aria-busy");
    if (polling) poll();
  }
}

function saveBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

async function poll() {
  if (!job) return;
  polling = true;
  try {
    const res = await fetch(`/api/job/${job}`, { credentials: "omit" });
    if (!res.ok) {
      stopPoll();
      el.standfirst.textContent = "this job expired — paste the link again";
      return;
    }
    render(await res.json());
  } catch {
    stopPoll();
    el.standfirst.textContent = "lost contact with server";
  } finally {
    polling = false;
  }
}

function startPoll() {
  stopPoll();
  poll();
  pollTimer = setInterval(poll, 2500);
}

function stopPoll() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = null;
}

el.intake.addEventListener("submit", async (e) => {
  e.preventDefault();
  const link = el.link.value.trim();
  if (!link) return;

  const creds = readCreds();
  const q = readQobuz();
  if (!creds.client_id || !creds.client_secret) {
    el.standfirst.textContent = "add your Spotify keys first";
    openSettings();
    return;
  }

  el.go.disabled = true;
  el.standfirst.textContent = "reading link…";
  views.clear();
  el.rows.replaceChildren();
  el.meter.style.width = "0%";
  el.zip.hidden = true;
  job = null;
  stopPoll();

  try {
    const res = await fetch("/api/resolve", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "omit",
      body: JSON.stringify({
        link,
        format: readFormat(),
        qobuz_email: q.email,
        qobuz_password: q.password,
        qobuz_quality: 6,
        lossless_strict: q.strict === true,
        ...creds,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "could not read that link");
    job = data.id;
    startPoll();
  } catch (err) {
    el.standfirst.textContent = String(err.message || err);
  } finally {
    el.go.disabled = false;
  }
});

el.zip.addEventListener("click", () => {
  if (!job) return;
  // A streaming zip must be a real navigation: buffering 400 MB in a blob would
  // defeat the whole point of streaming it.
  window.location.href = `/api/job/${job}/zip`;
});

/* ----------------------------------------------------------------- settings */

function openSettings() {
  const creds = readCreds();
  el.clientId.value = creds.client_id || "";
  el.clientSecret.value = creds.client_secret || "";
  const qq = readQobuz();
  el.qobuzEmail.value = qq.email || "";
  el.qobuzPassword.value = qq.password || "";
  el.losslessStrict.checked = qq.strict === true;
  applyTheme(localStorage.getItem(STORE.theme));
  applyFormat(readFormat());
  el.settings.showModal();
}

el.openSettings.addEventListener("click", openSettings);

el.formats.addEventListener("click", (e) => {
  const b = e.target.closest(".seg");
  if (b) applyFormat(b.dataset.format);
});

el.swatches.addEventListener("click", (e) => {
  const b = e.target.closest(".swatch");
  if (b) applyTheme(b.dataset.theme);
});

el.saveSettings.addEventListener("click", () => {
  writeCreds({
    client_id: el.clientId.value.trim(),
    client_secret: el.clientSecret.value.trim(),
  });
  writeQobuz({
    email: el.qobuzEmail.value.trim(),
    password: el.qobuzPassword.value,
    strict: el.losslessStrict.checked,
  });
  applyTheme(localStorage.getItem(STORE.theme));
  applyFormat(readFormat());
  el.settings.close();
  el.standfirst.textContent = "saved to this browser";
});

/* hide the close-on-enter behaviour of method="dialog" forms */
for (const b of el.settings.querySelectorAll('button[value="close"]')) {
  b.addEventListener("click", (e) => {
    e.preventDefault();
    if (b.id === "save-settings") el.saveSettings.click();
    else el.settings.close();
  });
}

/* -------------------------------------------------------------------- donate */

const donateBtn = document.getElementById("donate");
const donateSheet = document.getElementById("donate-sheet");

if (donateBtn && donateSheet && window.VYBE_PAYPAL_CLIENT_ID) {
  let rendered = false;

  const renderPaypal = () => {
    if (rendered || !window.paypal || !window.paypal.Buttons) return false;
    try {
      window.paypal.Buttons({
        style: { shape: "rect", color: "black", layout: "vertical", label: "donate" },
        createOrder: (data, actions) => actions.order.create({
          purchase_units: [{ description: "VYBE donation", amount: { value: "3.00", currency_code: "USD" } }],
        }),
        onApprove: (data, actions) => actions.order.capture().then(() => {
          const s = document.getElementById("donate-status");
          s.hidden = false;
          s.textContent = "thank you — donation received.";
        }),
        onError: () => {
          const s = document.getElementById("donate-status");
          s.hidden = false;
          s.textContent = "paypal could not complete that. please try again.";
        },
      }).render("#paypal-button-container");
      rendered = true;
      return true;
    } catch {
      return false;
    }
  };

  donateBtn.addEventListener("click", () => {
    donateSheet.showModal();
    // The SDK may still be loading on first open; poll briefly for it.
    if (!renderPaypal()) {
      let tries = 0;
      const t = setInterval(() => {
        if (renderPaypal() || ++tries > 20) clearInterval(t);
      }, 250);
    }
  });

  document.getElementById("close-donate").addEventListener("click", () => donateSheet.close());
}

/* --------------------------------------------------------------------- boot */

el.swatches.innerHTML = THEMES.map((t) =>
  `<button class="swatch" type="button" data-theme="${t}" aria-label="${t} theme"
     aria-pressed="false" style="--sw: var(--accent-${t})"></button>`
).join("");

// Swatches need each theme's own accent colour regardless of the active theme.
const ACCENTS = { sage: "#B6D6BF", lilac: "#CFC2E8", butter: "#EDE6C4", blush: "#F0D2D6", slate: "#C2CEDA" };
for (const b of el.swatches.querySelectorAll(".swatch")) {
  b.style.setProperty("--sw", ACCENTS[b.dataset.theme]);
}

applyTheme(localStorage.getItem(STORE.theme) || "sage");
applyFormat(readFormat());
el.link.focus();
