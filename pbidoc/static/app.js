"use strict";

const $ = (id) => document.getElementById(id);

const RULE_LABELS = {
  extra_spaces: "Extra spaces",
  underscore: "Underscores instead of spaces",
  camel_case: "Words run together",
  default_name: "Default names, such as Table1",
  starts_lowercase: "Starts with a lowercase letter",
  measure_matches_column: "Measure has the same name as a column",
  ignore_hidden: "Skip hidden items",
};

let sections = [];
let current = 0;

/** Create an element. Text is always set as text, never as HTML. */
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

async function call(url, options) {
  let response;
  try {
    response = await fetch(url, options);
  } catch {
    throw new Error("The app has stopped. Start it again, then reload this page.");
  }
  const data = await response.json().catch(() => ({}));
  if (data.signIn) location.reload(); // shows the sign-in page
  if (!response.ok) throw new Error(data.error || `Something went wrong (error ${response.status}).`);
  return data;
}

function show(view) {
  for (const id of ["upload", "working", "result"]) $(id).hidden = id !== view;
  $("another").hidden = view !== "result";
}

// ---------- upload

async function loadRules() {
  const { rules: defaults, shared } = await call("/api/settings");
  if (shared) {
    $("needs-user-text").textContent = "It is open on the computer that runs this app. Ask the person who shared it to close any message window there.";
    $("working-hint").textContent = "Files are processed one at a time, so yours may wait for others to finish.";
  }
  for (const [name, label] of Object.entries(RULE_LABELS)) {
    const box = el("input", { type: "checkbox", checked: defaults[name] });
    box.dataset.rule = name;
    $("rules").append(el("label", {}, box, label));
  }
  const prefixes = el("input", { type: "text", id: "prefixes", value: defaults.technical_prefix.join(", ") });
  $("rules").append(el("label", { className: "prefixes" }, "Technical prefixes to flag", prefixes));
}

function readRules() {
  const rules = { technical_prefix: $("prefixes").value.split(",") };
  for (const box of document.querySelectorAll("[data-rule]")) rules[box.dataset.rule] = box.checked;
  return rules;
}

function drawStages(stages, active) {
  const now = stages.indexOf(active);
  $("stages").replaceChildren(
    ...stages.map((s, i) => el("li", { textContent: s, className: i < now ? "done" : i === now ? "now" : "" }))
  );
}

async function processFile(file) {
  $("error").hidden = true;
  $("needs-user").hidden = true;
  $("file-name").textContent = file.name;
  $("stages").replaceChildren(el("li", { className: "now", textContent: "Uploading" }));
  show("working");
  try {
    await call(`/api/check?size=${file.size}`);
    const form = new FormData();
    form.append("rules", JSON.stringify(readRules()));
    form.append("file", file);
    const { job } = await call("/api/upload", { method: "POST", headers: { "X-Pbidoc": "1" }, body: form });
    for (;;) {
      const status = await call(`/api/jobs/${job}`);
      if (status.error) throw new Error(status.error);
      if (status.result) return showResult({ id: job, ...status.result });
      drawStages(status.stages, status.stage);
      $("needs-user").hidden = !status.needsUser;
      await new Promise((resolve) => setTimeout(resolve, 700));
    }
  } catch (error) {
    show("upload");
    $("error").textContent = error.message;
    $("error").hidden = false;
  }
}

// ---------- results

function showResult(data) {
  const facts = Object.fromEntries(data.summary);
  $("name").textContent = facts.Model;
  $("meta").textContent = `Documented ${facts["Documented on"]}. Report checked: ${facts["Report checked"]}. Data quality: ${facts["Data quality score"]} (${facts["Data status"]}).`;
  $("excel").href = `/api/download/${data.id}/excel`;
  $("pdf").href = `/api/download/${data.id}/pdf`;
  const lead = data.sections.slice(0, 4); // health check and data quality
  const others = data.sections.slice(4);
  sections = [...lead, { title: "Summary", headers: ["Item", "Value"], rows: data.summary, note: "" }, ...others];
  $("tabs").replaceChildren(
    ...sections.map((s, i) => {
      const tab = el("button", { type: "button", textContent: s.title });
      tab.setAttribute("role", "tab");
      if (s.title !== "Summary") tab.append(el("span", { className: "n", textContent: s.rows.length }));
      tab.addEventListener("click", () => openTab(i));
      return tab;
    })
  );
  show("result");
  openTab(0);
}

function openTab(index) {
  current = index;
  [...$("tabs").children].forEach((tab, i) => {
    tab.setAttribute("aria-selected", i === index);
    tab.tabIndex = i === index ? 0 : -1;
  });
  $("search").value = "";
  $("note").textContent = sections[index].note;
  $("note").hidden = !sections[index].note;
  $("panel").scrollTo(0, 0);
  drawTable();
}

function drawTable() {
  const { headers, rows } = sections[current];
  const wanted = $("search").value.trim().toLowerCase();
  const shown = wanted ? rows.filter((r) => r.some((v) => String(v).toLowerCase().includes(wanted))) : rows;
  $("count").textContent = wanted ? `${shown.length} of ${rows.length}` : "";
  if (!shown.length) {
    $("panel").replaceChildren(el("p", { className: "none", textContent: rows.length ? "No matches." : "None found." }));
    return;
  }
  // Leave out columns that are empty for the whole model.
  const used = headers.map((_, i) => i).filter((i) => rows.some((r) => r[i] !== ""));
  const head = el("tr", {}, ...used.map((i) => el("th", { scope: "col", textContent: headers[i] })));
  const body = shown.map((r) => el("tr", {}, ...used.map((i) => cell(headers[i], r[i]))));
  $("panel").replaceChildren(el("table", {}, el("thead", {}, head), el("tbody", {}, ...body)));
  for (const code of $("panel").querySelectorAll("pre, .lines div")) {
    if (code.scrollHeight > code.clientHeight + 4) code.after(expander(code));
  }
}

function cell(header, value) {
  if (header.startsWith("DAX") && value) {
    return el("td", { className: "dax" }, el("pre", { textContent: String(value).replace(/^\s*\n|\s+$/g, "") }));
  }
  if (header === "Severity" || header === "Result") {
    return el("td", {}, el("span", { className: `tag ${value.toLowerCase()}`, textContent: value }));
  }
  if (["Usage", "Status"].includes(header) && !["Used", "Ready"].includes(value)) {
    return el("td", {}, el("span", { className: "tag", textContent: value }));
  }
  if (header === "Used by") return el("td", { className: "lines" }, el("div", { textContent: value }));
  const td = el("td", { textContent: value });
  if (["Table", "Column", "Measure", "Name", "Field", "Hierarchy", "Item"].includes(header)) td.className = "name";
  if (typeof value === "number") td.className = "num";
  return td;
}

function expander(code) {
  const button = el("button", { type: "button", className: "link", textContent: "Show all" });
  button.addEventListener("click", () => {
    button.textContent = code.classList.toggle("open") ? "Show less" : "Show all";
  });
  return button;
}

// ---------- events

$("file").addEventListener("change", () => {
  const [file] = $("file").files;
  $("file").value = ""; // lets the same file be chosen again
  if (file) processFile(file);
});
$("another").addEventListener("click", () => show("upload"));
$("search").addEventListener("input", drawTable);
$("tabs").addEventListener("keydown", (event) => {
  const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
  if (!step) return;
  openTab((current + step + sections.length) % sections.length);
  $("tabs").children[current].focus();
});

// Dropping works anywhere on the page, and never makes the browser open the file itself.
for (const name of ["dragover", "dragleave", "drop"]) {
  document.addEventListener(name, (event) => {
    event.preventDefault();
    $("drop").classList.toggle("over", name === "dragover");
    const file = name === "drop" && event.dataTransfer.files[0];
    if (file && $("working").hidden) processFile(file);
  });
}

loadRules();
