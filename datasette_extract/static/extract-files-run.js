const { url, files_url: filesUrl } = JSON.parse(document.getElementById("xf-data").textContent);
const $ = (id) => document.getElementById("xf-" + id);
const rows = new Map(); // id -> {row, tr, box}
let files = new Map();
let run = null;

const plural = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;
const el = (tag, props = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
};
const showError = (message) => {
  $("error").textContent = message || "";
  $("error").hidden = !message;
};

async function post(path, body) {
  const response = await fetch(url + path, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  const reply = await response.json().catch(() => ({ error: "The server did not reply properly" }));
  if (!reply.ok) throw new Error(reply.error);
  return reply;
}

const locked = () => ["saved", "saving"].includes(run.status);

function sourceCell(row) {
  const file = files.get(row.file_id);
  const where = row.page !== null ? `p. ${row.page}` : row.label;
  const td = el("td", { className: "xf-source" });
  td.append(el("a", { href: filesUrl + row.file_id, className: "xf-source-name", textContent: file ? file.filename : row.file_id }));
  if (where) {
    td.append(" ", row.url ? el("a", { href: row.url, target: "_blank", textContent: where }) : where);
  }
  const [style, label] =
    row.verified === 1 ? ["good", "Quote verified"]
    : row.verified === 0 ? ["bad", "Quote not found"]
    : ["none", "Read from an image"];
  td.append(" ", el("span", { className: "xf-badge " + style, textContent: label }));
  if (row.quote) {
    td.append(el("blockquote", {}, el("span", { className: row.verified === 1 ? "xf-quote-good" : "", textContent: row.quote })));
  }
  return td;
}

function valueCell(row, column) {
  const show = (v) => (v === null || v === undefined ? "" : String(v));
  const td = el("td", {
    className: "xf-value" + (column.type === "string" ? "" : " xf-number"),
    textContent: show(row.data[column.name]),
  });
  td.dataset.label = column.name;
  if (locked()) return td;
  td.contentEditable = "true";
  td.setAttribute("role", "textbox");
  td.setAttribute("aria-label", column.name);
  td.addEventListener("paste", (event) => {
    event.preventDefault();
    document.execCommand("insertText", false, event.clipboardData.getData("text/plain"));
  });
  td.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      td.blur();
    } else if (event.key === "Escape") {
      td.textContent = show(row.data[column.name]);
      td.blur();
    }
  });
  td.addEventListener("blur", async () => {
    if (td.textContent === show(row.data[column.name])) return;
    try {
      const reply = await queue({ id: row.id, column: column.name, value: td.textContent });
      row.data[column.name] = reply.value;
      td.textContent = show(reply.value);
      showError();
    } catch (error) {
      showError(`That change was not saved: ${error.message}`);
    }
  });
  return td;
}

// Changes are sent one at a time, in the order they were made
let changes = Promise.resolve();
function queue(body) {
  const sent = changes.then(() => post("/rows", body));
  changes = sent.catch(() => {});
  return sent;
}

async function select(ids, selected) {
  const apply = (value) => {
    ids.forEach((id) => rows.has(id) && (rows.get(id).row.selected = value));
    updateCounts();
  };
  apply(selected ? 1 : 0);
  try {
    await queue({ ids, selected });
  } catch (error) {
    apply(selected ? 0 : 1);
    showError(`That change was not saved: ${error.message}`);
  }
}

function addRow(row) {
  const box = el("input", { type: "checkbox" });
  box.setAttribute("aria-label", "Save this row");
  box.addEventListener("change", () => select([row.id], box.checked));
  const tr = el("tr", {}, el("td", { className: "xf-tick" }, box), sourceCell(row));
  run.columns.forEach((column) => tr.append(valueCell(row, column)));
  rows.set(row.id, { row, tr, box });
  $("rows").append(tr);
}

function updateCounts() {
  let ticked = 0;
  let doubtful = 0;
  for (const { row, tr, box } of rows.values()) {
    box.checked = !!row.selected;
    box.disabled = locked();
    tr.classList.toggle("xf-off", !row.selected);
    ticked += row.selected ? 1 : 0;
    doubtful += row.selected && row.verified === 0 ? 1 : 0;
  }
  $("all").checked = ticked > 0 && ticked === rows.size;
  $("all").indeterminate = ticked > 0 && ticked < rows.size;
  $("all").disabled = locked();
  $("untick").hidden = !doubtful || locked();
  $("untick").textContent = `Untick ${plural(doubtful, "row")} with unverified quotes`;
  $("save").textContent = `Save ${plural(ticked, "row")}`;
  $("save").disabled = !ticked || !["review", "interrupted"].includes(run.status);
  $("savebar").hidden = locked();
  $("review").hidden = !rows.size;
}

function showSaved(count, tableUrl) {
  $("saved").replaceChildren(
    `${plural(count, "row")} saved. `,
    el("a", { href: tableUrl, textContent: `View ${run.table}` })
  );
  $("saved").hidden = false;
}

function showFiles() {
  const all = [...files.values()];
  const count = (status) => all.filter((f) => f.status === status).length;
  const failed = all.filter((f) => f.status === "failed");
  const finished = count("done") + failed.length;
  // Long files count towards the bar as their parts finish
  const partial = all
    .filter((f) => f.status === "running" && f.parts)
    .reduce((sum, f) => sum + f.parts_done / f.parts, 0);
  $("progress").value = (finished + partial) / all.length;
  $("progress").hidden = run.status !== "running";
  const reading = all.filter((f) => f.status === "running").map((f) => f.filename);
  let text = `Finished ${finished} of ${plural(all.length, "file")}, ${plural(rows.size, "row")} found.`;
  if (run.status === "running" && reading.length) {
    text += ` Reading ${reading.slice(0, 2).join(", ")}${reading.length > 2 ? ` and ${reading.length - 2} more` : ""}…`;
  } else if (run.status === "interrupted") {
    text += " Datasette restarted before the rest were read.";
  } else if (run.status === "review" && !rows.size) {
    text += " Nothing matched your description. Try describing the rows differently.";
  }
  $("status").textContent = text;
  $("problems").hidden = !failed.length || locked();
  $("problems-title").textContent = `${plural(failed.length, "file")} could not be read fully`;
  const busy = run.status === "running";
  $("retry-all").disabled = busy;
  $("retry-all").hidden = failed.length < 2;
  $("failed").replaceChildren(
    ...failed.map((file) => {
      const button = el("button", { type: "button", textContent: "Retry", disabled: busy });
      button.addEventListener("click", () => retry(file.file_id));
      return el("li", {}, el("span", {}, el("strong", { textContent: file.filename }), ` ${file.error}`), button);
    })
  );
}

async function retry(file) {
  showError();
  try {
    await post("/retry", file ? { file } : {});
    await poll();
  } catch (error) {
    showError(error.message);
  }
}

let timer = null;
let failures = 0;
async function poll() {
  clearTimeout(timer);
  let delay = 1200;
  try {
    const after = rows.size ? Math.max(...rows.keys()) : 0;
    const response = await fetch(`${url}.json?after=${after}`);
    const data = await response.json();
    if (!data.ok) throw new Error(data.error || "This extraction is not available");
    failures = 0;
    run = data.run;
    files = new Map(data.files.map((f) => [f.file_id, f]));
    const current = new Set(data.row_ids);
    for (const [id, { tr }] of rows) {
      if (!current.has(id)) {
        tr.remove();
        rows.delete(id);
      }
    }
    data.rows.forEach((row) => rows.has(row.id) || addRow(row));
    showFiles();
    updateCounts();
    if (run.status === "saved") showSaved(run.saved_count, run.table_url);
  } catch (error) {
    failures += 1;
    delay = 5000;
    if (failures > 1) showError(`Lost contact with Datasette, still trying. ${error.message}`);
  }
  if (failures || !run || ["running", "saving"].includes(run.status)) {
    timer = setTimeout(poll, delay);
  } else {
    showErrorIfStale();
  }
}
const showErrorIfStale = () => $("error").textContent.startsWith("Lost contact") && showError();

$("all").addEventListener("change", () => select([...rows.keys()], $("all").checked));
$("untick").addEventListener("click", () =>
  select([...rows.values()].filter(({ row }) => row.verified === 0).map(({ row }) => row.id), false)
);
$("retry-all").addEventListener("click", () => retry());
$("save").addEventListener("click", async () => {
  showError();
  $("save").disabled = true;
  try {
    // Includes an edit that lost focus to this click
    await changes;
    await post("/save", { sources: $("sources").checked });
    // Redraw from the server, now read-only
    rows.forEach(({ tr }) => tr.remove());
    rows.clear();
    await poll();
    $("saved").scrollIntoView({ block: "center" });
  } catch (error) {
    showError(error.message);
    updateCounts();
  }
});
poll();
