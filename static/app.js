// DeepRead AI frontend: upload a contract, poll the analysis job, render the risk report.
"use strict";

const API = {
  upload: "/api/analyze/upload",
  job: (id) => `/api/jobs/${encodeURIComponent(id)}`,
};
const POLL_INTERVAL_MS = 1000;
const MAX_POLL_FAILURES = 30;          // ~30 s of the server being unreachable before giving up
const MAX_UPLOAD_BYTES = 25 * 1024 * 1024;
const ALLOWED_EXTENSIONS = [".pdf", ".docx", ".pptx", ".xlsx", ".xls", ".jpg", ".jpeg", ".png", ".zip"];
const CLAMP_CHARS = 520;               // clause text longer than this starts collapsed
const SESSION_KEY = "deepread.activeJob";

// Human-readable names for the keys in RISK_CATEGORY_KEYS (worker.py).
// Unknown keys fall back to a title-cased version of the key.
const CATEGORY_LABELS = {
  termination: "Termination",
  exclusivity: "Exclusivity",
  liability: "Liability & Indemnity",
  ip: "Intellectual Property",
  payment: "Payment",
  performance: "Performance",
  dispute: "Dispute Resolution",
  confidentiality: "Confidentiality",
  renewal: "Renewal",
  morality: "Morality",
  compliance: "Compliance",
  warranties: "Warranties",
  assignment: "Assignment",
  force_majeure: "Force Majeure",
  post_termination: "Post-Termination",
};
const categoryLabel = (key) =>
  CATEGORY_LABELS[key] || key.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());

// Pipeline stages in the order the backend reports them (see report_progress() in worker.py).
const STEPS = [
  { stage: "extract", label: "Extract text" },
  { stage: "index", label: "Chunk and build keyword index" },
  { stage: "embed", label: "Generate embeddings" },
  { stage: "store", label: "Save to vector store" },
  { stage: "retrieve", label: "Retrieve clauses for each risk category" },
  { stage: "analyze", label: "Analyse risks with the LLM" },
];
const STAGE_ORDER = ["upload", ...STEPS.map((s) => s.stage), "done"];

// ---------- DOM helpers ----------
const $ = (id) => document.getElementById(id);
const views = ["upload", "progress", "results", "error"];
function showView(name) {
  views.forEach((v) => ($(`view-${v}`).hidden = v !== name));
  if (name !== "results") closeChat();
  else $("chat-fab").hidden = !$("chat").hidden;
  window.scrollTo({ top: 0 });
}
function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}
function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}
function formatDuration(seconds) {
  const s = Math.round(seconds);
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
}

// ---------- Upload view ----------
let selectedFile = null;

function renderCategoryPills() {
  const list = $("category-pills");
  Object.keys(CATEGORY_LABELS).forEach((key) => list.appendChild(el("li", "", categoryLabel(key))));
}

function setUploadError(message) {
  $("upload-error").textContent = message || "";
  $("upload-error").hidden = !message;
}

function selectFile(file) {
  setUploadError("");
  if (!file) return;
  const ext = file.name.includes(".") ? file.name.slice(file.name.lastIndexOf(".")).toLowerCase() : "";
  if (!ALLOWED_EXTENSIONS.includes(ext)) {
    return setUploadError(`"${file.name}" isn't a supported file type. Use PDF, DOCX, PPTX, XLSX, PNG/JPG or ZIP.`);
  }
  if (file.size > MAX_UPLOAD_BYTES) {
    return setUploadError(`"${file.name}" is ${formatBytes(file.size)}. The limit is 25 MB.`);
  }
  selectedFile = file;
  $("file-name").textContent = file.name;
  $("file-size").textContent = formatBytes(file.size);
  $("file-chip").hidden = false;
  $("dropzone").hidden = true;
  $("analyze-btn").disabled = false;
}

function clearFile() {
  selectedFile = null;
  $("file-input").value = "";
  $("file-chip").hidden = true;
  $("dropzone").hidden = false;
  $("analyze-btn").disabled = true;
}

function initUpload() {
  const dropzone = $("dropzone");
  $("file-input").addEventListener("change", (e) => selectFile(e.target.files[0]));
  $("file-clear").addEventListener("click", clearFile);

  ["dragenter", "dragover"].forEach((type) =>
    dropzone.addEventListener(type, (e) => { e.preventDefault(); dropzone.classList.add("is-dragover"); })
  );
  ["dragleave", "drop"].forEach((type) =>
    dropzone.addEventListener(type, (e) => { e.preventDefault(); dropzone.classList.remove("is-dragover"); })
  );
  dropzone.addEventListener("drop", (e) => selectFile(e.dataTransfer.files[0]));
  // Stop the browser from opening a file dropped outside the drop zone.
  window.addEventListener("dragover", (e) => e.preventDefault());
  window.addEventListener("drop", (e) => e.preventDefault());

  $("upload-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!selectedFile) return;
    const button = $("analyze-btn");
    button.disabled = true;
    button.textContent = "Uploading…";
    try {
      await uploadAndAnalyse(selectedFile);
    } catch (err) {
      setUploadError(err.message === "Failed to fetch" ? "Couldn't reach the server. Is the API running?" : err.message);
    } finally {
      button.disabled = !selectedFile;
      button.textContent = "Analyse contract";
    }
  });
}

// Uploads a file and switches to the progress view. The file is remembered so that an
// analysis with failed categories can be re-run (the document is already indexed then).
let lastUploadedFile = null;
async function uploadAndAnalyse(file) {
  const body = new FormData();
  body.append("file", file);
  const res = await fetch(API.upload, { method: "POST", body });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `Upload failed (HTTP ${res.status}).`);
  lastUploadedFile = file;
  sessionStorage.setItem(SESSION_KEY, JSON.stringify({ jobId: data.job_id, filename: file.name }));
  startProgress(data.job_id, file.name);
}

// ---------- Progress view ----------
let pollTimer = null;

function renderSteps() {
  const list = $("steps");
  list.replaceChildren();
  STEPS.forEach(({ stage, label }) => {
    const li = el("li", "step");
    li.dataset.stage = stage;
    const dot = el("span", "step__dot");
    li.append(dot, el("span", "step__label", label), el("span", "step__note"));
    list.appendChild(li);
  });
}

const CHECK_SVG = '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12l5 5 9-10"/></svg>';

function updateProgress(job) {
  const pct = Math.max(0, Math.min(100, job.progress || 0));
  $("progress-fill").style.width = `${pct}%`;
  $("progress-bar").setAttribute("aria-valuenow", String(Math.round(pct)));
  $("progress-percent").textContent = `${Math.round(pct)}%`;
  $("progress-message").textContent = job.message || "";
  $("progress-elapsed").textContent = formatDuration(job.elapsed_seconds || 0);

  const cached = Boolean(job.cached);
  const current = STAGE_ORDER.indexOf(job.stage);

  document.querySelectorAll("#steps .step").forEach((li) => {
    const idx = STAGE_ORDER.indexOf(li.dataset.stage);
    const isIndexStep = idx <= STAGE_ORDER.indexOf("store");
    const done = idx < current || job.stage === "done" || (cached && isIndexStep);
    const active = !done && idx === current;
    li.classList.toggle("is-done", done);
    li.classList.toggle("is-active", active);
    li.classList.toggle("is-skipped", cached && isIndexStep);
    li.querySelector(".step__dot").innerHTML = done ? CHECK_SVG : "";

    let note = "";
    if (cached && isIndexStep) note = "already indexed";
    else if (active) {
      const m = (job.message || "").match(/\((\d+\/\d+)/);
      if (m) note = m[1] + (li.dataset.stage === "embed" ? " batches" : " categories");
    }
    li.querySelector(".step__note").textContent = note;
  });
}

function startProgress(jobId, filename) {
  $("progress-filename").textContent = filename;
  renderSteps();
  updateProgress({ progress: 0, stage: "upload", message: "Upload received, starting analysis…", elapsed_seconds: 0 });
  showView("progress");

  let failures = 0;
  const poll = async () => {
    try {
      const res = await fetch(API.job(jobId), { cache: "no-store" });
      if (res.status === 404) throw Object.assign(new Error("This analysis job no longer exists on the server (it may have restarted). Please upload the document again."), { fatal: true });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const job = await res.json();
      failures = 0;
      updateProgress(job);

      if (job.status === "done") {
        sessionStorage.removeItem(SESSION_KEY);
        // Let the bar visibly reach 100% before switching views.
        setTimeout(() => renderResults(job), 500);
        return;
      }
      if (job.status === "error") {
        sessionStorage.removeItem(SESSION_KEY);
        return showError(job.error || "The analysis failed.");
      }
    } catch (err) {
      failures += 1;
      if (err.fatal || failures >= MAX_POLL_FAILURES) {
        sessionStorage.removeItem(SESSION_KEY);
        return showError(err.fatal ? err.message : "Lost connection to the server while the analysis was running.");
      }
    }
    pollTimer = setTimeout(poll, POLL_INTERVAL_MS);
  };
  clearTimeout(pollTimer);
  poll();
}

// ---------- Results view ----------
const state = { result: null, filename: "", level: "all", category: "all", query: "" };

function renderResults(job) {
  const result = job.result;
  state.result = result;
  state.filename = job.filename;
  state.level = "all";
  state.category = "all";
  state.query = "";

  $("results-filename").textContent = job.filename;
  const failed = result.categories_failed || [];
  const analysed = result.categories_checked.length - failed.length;
  $("results-meta").textContent = failed.length
    ? `Analysed ${analysed} of ${result.categories_checked.length} risk categories · ${formatDuration(job.elapsed_seconds)}`
    : `Checked against ${result.categories_checked.length} risk categories · analysed in ${formatDuration(job.elapsed_seconds)}`;
  renderFailedWarning(failed);
  $("stat-total").textContent = result.total_risks_found;
  $("stat-high").textContent = result.high_risk_count;
  $("stat-medium").textContent = result.medium_risk_count;
  $("stat-low").textContent = result.low_risk_count;

  // Category filter: only categories that have at least one flagged clause.
  const counts = {};
  result.risky_clauses.forEach((c) => c.risk_categories.forEach((k) => (counts[k] = (counts[k] || 0) + 1)));
  const select = $("category-filter");
  select.replaceChildren(new Option("All categories", "all"));
  result.categories_checked
    .filter((k) => counts[k])
    .forEach((k) => select.appendChild(new Option(`${categoryLabel(k)} (${counts[k]})`, k)));
  $("search").value = "";

  // Categories with nothing flagged.
  const failedKeys = new Set(failed.map((f) => f.category));
  const clean = result.categories_checked.filter((k) => !counts[k] && !failedKeys.has(k));
  $("clean-pills").replaceChildren(...clean.map((k) => el("li", "", categoryLabel(k))));
  $("clean-categories").hidden = clean.length === 0;

  setLevel("all");
  resetChat();
  showView("results");
}

// Warns that some categories could not be analysed, so their risks may be missing.
function renderFailedWarning(failed) {
  const box = $("failed-warning");
  box.hidden = failed.length === 0;
  if (!failed.length) return;
  const names = failed.map((f) => categoryLabel(f.category)).join(", ");
  const reasons = [...new Set(failed.map((f) => f.reason))].join("; ");
  $("failed-title").textContent =
    `${failed.length} ${failed.length === 1 ? "category" : "categories"} could not be analysed: ${names}`;
  $("failed-text").textContent =
    `Risks in ${failed.length === 1 ? "this category" : "these categories"} may be missing from the report (${reasons}). ` +
    (lastUploadedFile ? "Running the analysis again usually fixes this." : "Upload the document again to retry.");
  $("failed-retry").hidden = !lastUploadedFile;
}

function setLevel(level) {
  state.level = level;
  document.querySelectorAll(".segmented button").forEach((b) => b.classList.toggle("is-active", b.dataset.level === level));
  renderClauses();
}

// Appends text to `parent`, wrapping case-insensitive matches of `query` in <mark>. Never uses innerHTML.
function appendHighlighted(parent, text, query) {
  if (!query) return parent.append(text);
  const lower = text.toLowerCase();
  let i = 0;
  for (let hit = lower.indexOf(query, i); hit !== -1; hit = lower.indexOf(query, i)) {
    parent.append(text.slice(i, hit), el("mark", "", text.slice(hit, hit + query.length)));
    i = hit + query.length;
  }
  parent.append(text.slice(i));
}

function renderClauses() {
  const { result, level, category } = state;
  const query = state.query.trim().toLowerCase();
  const list = $("clause-list");
  list.replaceChildren();

  const clauses = result.risky_clauses
    .map((c, i) => ({ ...c, number: i + 1 }))
    .filter((c) => level === "all" || c.risk_level === level)
    .filter((c) => category === "all" || c.risk_categories.includes(category))
    .filter((c) => !query || [c.clause_text, c.explanation, c.recommendation].some((t) => t.toLowerCase().includes(query)));

  $("showing").textContent = `Showing ${clauses.length} of ${result.total_risks_found} risky clauses`;

  if (result.total_risks_found === 0) {
    list.appendChild(el("div", "card empty", "No risky clauses were flagged in this document."));
    return;
  }
  if (clauses.length === 0) {
    list.appendChild(el("div", "card empty", "No clauses match these filters."));
    return;
  }

  const template = $("clause-template");
  clauses.forEach((c) => {
    const node = template.content.firstElementChild.cloneNode(true);
    const lvl = ["high", "medium", "low"].includes(c.risk_level) ? c.risk_level : "low";
    node.classList.add(`clause--${lvl}`);
    node.id = `clause-${c.number}`;
    node.querySelector(".clause__num").textContent = `#${c.number}`;
    node.querySelector(".clause__ask").addEventListener("click", () => askAboutClause(c.number));
    const badge = node.querySelector(".badge");
    badge.classList.add(`badge--${lvl}`);
    badge.textContent = `${lvl} risk`;
    const tags = node.querySelector(".clause__tags");
    c.risk_categories.forEach((k) => tags.appendChild(el("span", "tag", categoryLabel(k))));

    const text = node.querySelector(".clause__text");
    appendHighlighted(text, c.clause_text, query);
    if (c.clause_text.length > CLAMP_CHARS && !query) {
      text.classList.add("is-clamped");
      const toggle = node.querySelector(".clause__toggle");
      toggle.hidden = false;
      toggle.addEventListener("click", () => {
        const clamped = text.classList.toggle("is-clamped");
        toggle.textContent = clamped ? "Show full clause" : "Show less";
      });
    }
    appendHighlighted(node.querySelector(".clause__explanation"), c.explanation || "—", query);
    appendHighlighted(node.querySelector(".clause__recommendation"), c.recommendation || "—", query);
    list.appendChild(node);
  });
}

function initResults() {
  document.querySelectorAll(".segmented button, .stat").forEach((b) =>
    b.addEventListener("click", () => setLevel(b.dataset.level))
  );
  $("category-filter").addEventListener("change", (e) => { state.category = e.target.value; renderClauses(); });
  let debounce;
  $("search").addEventListener("input", (e) => {
    clearTimeout(debounce);
    debounce = setTimeout(() => { state.query = e.target.value; renderClauses(); }, 150);
  });
  $("download-btn").addEventListener("click", () => {
    const blob = new Blob([JSON.stringify(state.result, null, 2)], { type: "application/json" });
    const a = el("a");
    a.href = URL.createObjectURL(blob);
    a.download = `${state.filename.replace(/\.[^.]+$/, "")}-risk-report.json`;
    a.click();
    URL.revokeObjectURL(a.href);
  });
  $("new-btn").addEventListener("click", resetToUpload);
  $("failed-retry").addEventListener("click", async () => {
    if (!lastUploadedFile) return;
    const button = $("failed-retry");
    button.disabled = true;
    try {
      await uploadAndAnalyse(lastUploadedFile);
    } catch (err) {
      $("failed-text").textContent = `Could not restart the analysis: ${err.message}`;
    } finally {
      button.disabled = false;
    }
  });
  $("retry-btn").addEventListener("click", resetToUpload);
}

// ---------- Chat ----------
// The browser keeps the conversation and sends the report + recent history with each
// question; the server streams newline-delimited JSON events back (see chat.py).
const CHAT_HISTORY_MESSAGES = 6;   // last 3 exchanges
const chat = { messages: [], busy: false };

function openChat() {
  $("chat").hidden = false;
  $("chat-fab").hidden = true;
  document.body.classList.add("chat-open");
  setTimeout(() => $("chat-input").focus(), 50);
}

function closeChat() {
  $("chat").hidden = true;
  document.body.classList.remove("chat-open");
  $("chat-fab").hidden = $("view-results").hidden;
}

function resetChat() {
  chat.messages = [];
  chat.busy = false;
  $("chat-messages").querySelectorAll(".msg").forEach((n) => n.remove());
  $("chat-empty").hidden = false;
  $("chat-input").value = "";
  renderStarters();
  updateSendState();
}

function renderStarters() {
  const starters = [
    "Summarise the main risks in plain English",
    "Which clauses should I negotiate first?",
    "What are the payment terms?",
  ];
  if (state.result && state.result.risky_clauses.length) starters.push("Explain clause #1 in simple terms");
  $("chat-starters").replaceChildren(...starters.map((q) => {
    const b = el("button", "", q);
    b.type = "button";
    b.addEventListener("click", () => sendQuestion(q));
    return b;
  }));
}

function updateSendState() {
  $("chat-send").disabled = chat.busy || !$("chat-input").value.trim();
}

function scrollChat(force) {
  const box = $("chat-messages");
  if (force || box.scrollHeight - box.scrollTop - box.clientHeight < 140) box.scrollTop = box.scrollHeight;
}

function askAboutClause(number) {
  openChat();
  sendQuestion(`Explain clause #${number} in simple terms: why is it risky and what should I negotiate?`);
}

// Scrolls the report to clause card #n (clearing filters if they hide it) and flashes it.
function goToClause(number) {
  let card = $(`clause-${number}`);
  if (!card) {
    state.category = "all";
    state.query = "";
    $("category-filter").value = "all";
    $("search").value = "";
    setLevel("all");
    card = $(`clause-${number}`);
  }
  if (!card) return;
  if (window.innerWidth < 1180) closeChat();   // the chat covers the report on narrow screens
  card.scrollIntoView({ behavior: "smooth", block: "center" });
  card.classList.remove("is-flash");
  void card.offsetWidth;                         // restart the animation
  card.classList.add("is-flash");
}

// --- Rendering answers: a small, safe Markdown subset + citation chips (never innerHTML) ---
const INLINE_RE = /\*\*([^*]+?)\*\*|\[\s*([CD]\d{1,3}(?:\s*[,;]\s*[CD]\d{1,3})*)\s*\]/g;

function makeCite(tag, ctx) {
  const kind = tag[0];
  const n = parseInt(tag.slice(1), 10);
  if (kind === "C") {
    if (n < 1 || n > ctx.numClauses) return null;
    const b = el("button", "cite cite--c", `#${n}`);
    b.type = "button";
    b.title = `Risk report: clause #${n} (click to view)`;
    b.addEventListener("click", () => goToClause(n));
    return b;
  }
  if (n < 1 || n > ctx.excerpts.length) return null;
  const b = el("button", "cite cite--d", `D${n}`);
  b.type = "button";
  b.title = "Contract text (click to view the passage)";
  b.addEventListener("click", () => ctx.showSource(n));
  return b;
}

function renderInline(parent, text, ctx) {
  let last = 0;
  for (const m of text.matchAll(INLINE_RE)) {
    parent.append(text.slice(last, m.index));
    if (m[1] !== undefined) {
      const strong = el("strong");
      renderInline(strong, m[1], ctx);
      parent.append(strong);
    } else {
      m[2].split(/\s*[,;]\s*/).forEach((tag) => {
        const chip = makeCite(tag.trim(), ctx);
        if (chip) parent.append(chip);
      });
    }
    last = m.index + m[0].length;
  }
  parent.append(text.slice(last));
}

function renderMarkdown(container, text, ctx) {
  container.replaceChildren();
  let para = null;
  let list = null;
  for (const raw of text.replace(/\r/g, "").split("\n")) {
    const line = raw.trimEnd();
    if (!line.trim()) { para = null; continue; }
    let m;
    if ((m = line.match(/^\s*[-*•]\s+(.*)$/)) || (m = line.match(/^\s*(\d+)[.)]\s+(.*)$/))) {
      const ordered = m.length === 3;
      const tag = ordered ? "OL" : "UL";
      if (!list || list.tagName !== tag || para) {
        list = el(tag.toLowerCase());
        container.append(list);
      }
      para = null;
      const li = el("li");
      if (ordered) li.value = parseInt(m[1], 10);
      renderInline(li, ordered ? m[2] : m[1], ctx);
      list.append(li);
      continue;
    }
    list = null;
    if ((m = line.match(/^#{1,6}\s+(.*)$/))) {
      const p = el("p");
      const strong = el("strong");
      renderInline(strong, m[1], ctx);
      p.append(strong);
      container.append(p);
      para = null;
      continue;
    }
    if (!para) { para = el("p"); container.append(para); }
    else para.append(el("br"));
    renderInline(para, line, ctx);
  }
}

function addUserMessage(text) {
  $("chat-messages").appendChild(el("div", "msg msg--user", text));
  scrollChat(true);
}

// Creates an assistant message and returns the functions that update it as events arrive.
function createBotMessage() {
  const node = el("div", "msg msg--bot");
  const status = el("div", "msg__status");
  const dots = el("span", "typing");
  dots.append(el("span"), el("span"), el("span"));
  const statusText = el("span", "", "Thinking…");
  status.append(dots, statusText);
  const body = el("div", "msg__body");
  node.append(status, body);
  $("chat-messages").appendChild(node);
  scrollChat(true);

  const ctx = { numClauses: state.result.risky_clauses.length, excerpts: [], showSource: () => {} };
  let sourcesBox = null;
  const sourceNodes = [];

  ctx.showSource = (n) => {
    const item = sourceNodes[n - 1];
    if (!item || !sourcesBox) return;
    item.hidden = false;
    sourcesBox.open = true;
    sourceNodes.forEach((s) => s.classList.toggle("is-active", s === item));
    item.scrollIntoView({ behavior: "smooth", block: "nearest" });
  };

  let pending = null;
  return {
    setStatus(message) { statusText.textContent = message; },
    setSources(excerpts) {
      ctx.excerpts = excerpts;
      sourcesBox = el("details", "sources");
      sourcesBox.hidden = true;
      const summary = el("summary", "", "Contract passages");
      const list = el("div", "sources__list");
      excerpts.forEach((e) => {
        const item = el("div", "source");
        item.hidden = true;
        const head = el("div", "source__head");
        head.append(el("span", "cite cite--d cite--static", e.tag));
        head.append(el("span", "", e.origin === "search" ? "Found by searching the contract" : `Around ${e.origin}`));
        item.append(head, el("div", "source__text", e.text));
        list.appendChild(item);
        sourceNodes.push(item);
      });
      sourcesBox.append(summary, list);
      node.appendChild(sourcesBox);
    },
    // Re-renders the streamed text at most once per animation frame.
    render(text) {
      pending = text;
      if (pending !== null && !this._raf) {
        this._raf = requestAnimationFrame(() => {
          this._raf = null;
          status.hidden = true;
          renderMarkdown(body, pending, ctx);
          scrollChat();
        });
      }
    },
    finish(text) {
      if (this._raf) { cancelAnimationFrame(this._raf); this._raf = null; }
      status.hidden = true;
      renderMarkdown(body, text, ctx);
      // Show only the passages the answer actually cites.
      const cited = new Set();
      for (const m of text.matchAll(INLINE_RE)) {
        if (!m[2]) continue;
        m[2].split(/\s*[,;]\s*/).filter((t) => t.startsWith("D"))
          .forEach((t) => cited.add(parseInt(t.slice(1), 10)));
      }
      sourceNodes.forEach((item, i) => (item.hidden = !cited.has(i + 1)));
      if (sourcesBox) {
        sourcesBox.hidden = cited.size === 0;
        sourcesBox.querySelector("summary").textContent =
          `Contract passages cited (${cited.size})`;
      }
      scrollChat();
    },
    error(message) {
      if (this._raf) { cancelAnimationFrame(this._raf); this._raf = null; }
      status.hidden = true;
      body.replaceChildren(el("div", "msg__error", message));
      scrollChat();
    },
  };
}

async function sendQuestion(rawText) {
  const question = rawText.trim();
  if (!question || chat.busy || !state.result) return;
  chat.busy = true;
  $("chat-input").value = "";
  autosizeInput();
  updateSendState();
  $("chat-empty").hidden = true;
  addUserMessage(question);
  const bot = createBotMessage();

  let streamed = "";
  let finalAnswer = null;
  let failed = false;
  const handle = (event) => {
    if (event.type === "status") bot.setStatus(event.message);
    else if (event.type === "sources") bot.setSources(event.excerpts);
    else if (event.type === "token") { streamed += event.text; bot.render(streamed); }
    else if (event.type === "done") finalAnswer = event.answer;
    else if (event.type === "error") { failed = true; bot.error(event.message); }
  };

  try {
    const res = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        document_id: state.result.document_id,
        question,
        report: state.result.risky_clauses,
        history: chat.messages.slice(-CHAT_HISTORY_MESSAGES),
      }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      const detail = typeof data.detail === "string" ? data.detail : `The server returned HTTP ${res.status}.`;
      throw new Error(detail);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let newline;
      while ((newline = buffer.indexOf("\n")) >= 0) {
        const line = buffer.slice(0, newline).trim();
        buffer = buffer.slice(newline + 1);
        if (line) handle(JSON.parse(line));
      }
    }
    if (buffer.trim()) handle(JSON.parse(buffer));

    if (finalAnswer !== null) {
      bot.finish(finalAnswer);
      chat.messages.push({ role: "user", content: question }, { role: "assistant", content: finalAnswer });
    } else if (!failed) {
      bot.error("The answer was cut off. Please try again.");
    }
  } catch (err) {
    bot.error(err.message === "Failed to fetch" ? "Couldn't reach the server. Is the API running?" : err.message);
  } finally {
    chat.busy = false;
    updateSendState();
  }
}

function autosizeInput() {
  const input = $("chat-input");
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, 140)}px`;
}

function initChat() {
  $("chat-fab").addEventListener("click", openChat);
  $("chat-close").addEventListener("click", closeChat);
  $("chat-clear").addEventListener("click", () => { if (!chat.busy) resetChat(); });
  const input = $("chat-input");
  input.addEventListener("input", () => { autosizeInput(); updateSendState(); });
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      sendQuestion(input.value);
    }
  });
  $("chat-form").addEventListener("submit", (e) => { e.preventDefault(); sendQuestion(input.value); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !$("chat").hidden) closeChat(); });
}

// ---------- Error / reset ----------
function showError(message) {
  clearTimeout(pollTimer);
  $("error-message").textContent = message;
  showView("error");
}

function resetToUpload() {
  clearTimeout(pollTimer);
  clearFile();
  setUploadError("");
  showView("upload");
}

// ---------- Boot ----------
const setTopbarHeight = () =>
  document.documentElement.style.setProperty("--topbar-h", `${document.querySelector(".topbar").offsetHeight}px`);
setTopbarHeight();
window.addEventListener("resize", setTopbarHeight);
renderCategoryPills();
initUpload();
initResults();
initChat();

// Resume a job that was running when the page was reloaded.
try {
  const active = JSON.parse(sessionStorage.getItem(SESSION_KEY) || "null");
  if (active && active.jobId) startProgress(active.jobId, active.filename);
} catch {
  sessionStorage.removeItem(SESSION_KEY);
}
