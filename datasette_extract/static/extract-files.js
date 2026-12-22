const form = document.getElementById("xf-form");
if (form) {
  const data = JSON.parse(document.getElementById("xf-data").textContent);
  const $ = (id) => document.getElementById("xf-" + id);
  const NEW = "";

  const post = async (path, extra = {}) => {
    const response = await fetch(data.url + path, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        files: data.files,
        description: $("description").value,
        mode: form.elements.mode.value,
        model: $("model").value,
        ...extra,
      }),
    });
    const reply = await response.json().catch(() => ({ error: "The server did not reply properly" }));
    if (!reply.ok) throw new Error(reply.error);
    return reply;
  };

  const showError = (message) => {
    $("error").textContent = message || "";
    $("error").hidden = !message;
  };

  const el = (tag, props = {}, ...children) => {
    const node = Object.assign(document.createElement(tag), props);
    node.append(...children);
    return node;
  };

  function addColumn({ name = "", type = "string", hint = "" } = {}, fixed = false) {
    const select = el("select", { ariaLabel: "Type" });
    for (const [value, label] of [["string", "Text"], ["integer", "Integer"], ["number", "Decimal"]]) {
      select.append(new Option(label, value, false, value === type));
    }
    select.disabled = fixed;
    const remove = el("button", { type: "button", className: "xf-plain", textContent: "×", title: "Remove column" });
    remove.setAttribute("aria-label", "Remove column " + name);
    const row = el(
      "div",
      { className: "xf-column" },
      el("input", { type: "text", value: name, readOnly: fixed, ariaLabel: "Column name", placeholder: "Name" }),
      select,
      el("input", { type: "text", value: hint, className: "xf-hint", ariaLabel: "Hint", placeholder: "Hint, such as YYYY-MM-DD" }),
      remove
    );
    remove.addEventListener("click", () => row.remove());
    $("columns").append(row);
    return row;
  }

  const setColumns = (columns, fixed) => {
    $("columns").replaceChildren();
    columns.forEach((c) => addColumn(c, fixed));
  };

  const readColumns = () =>
    [...$("columns").children]
      .map((row) => {
        const [name, type, hint] = row.querySelectorAll("input, select");
        return { name: name.value.trim(), type: type.value, hint: hint.value.trim() };
      })
      .filter((c) => c.name);

  function databaseChanged() {
    const target = data.targets[$("database").value];
    $("target").replaceChildren();
    if (!target) return;
    if (target.create) $("target").append(new Option("New table", NEW));
    Object.keys(target.tables).forEach((t) => $("target").append(new Option(t, t)));
    targetChanged();
  }

  let wasExisting = false;
  function targetChanged() {
    const table = $("target").value;
    const existing = table !== NEW;
    $("name-field").hidden = existing;
    $("suggest-area").hidden = $("add").hidden = existing;
    if (existing) {
      setColumns(data.targets[$("database").value].tables[table], true);
    } else if (wasExisting || !$("columns").children.length) {
      setColumns([{}, {}, {}], false);
    }
    wasExisting = existing;
  }

  const names = Object.keys(data.targets);
  names.forEach((name) => $("database").append(new Option(name, name)));
  $("no-target").hidden = names.length > 0;
  $("start").disabled = !names.length;
  $("database").addEventListener("change", databaseChanged);
  $("target").addEventListener("change", targetChanged);
  databaseChanged();
  $("add").addEventListener("click", () => addColumn().querySelector("input").focus());

  $("suggest").addEventListener("click", async () => {
    showError();
    $("suggest").disabled = true;
    const note = $("suggest-note").textContent;
    $("suggest-note").textContent = "Reading a sample of the files…";
    try {
      const reply = await post("/suggest");
      setColumns(reply.columns);
      if (!$("table").value.trim()) $("table").value = reply.table;
      $("suggest-note").textContent = "Change anything that isn't right.";
    } catch (error) {
      $("suggest-note").textContent = note;
      showError(error.message);
    }
    $("suggest").disabled = false;
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    showError();
    const isNew = $("target").value === NEW;
    const table = isNew ? $("table").value.trim() : $("target").value;
    if (!readColumns().length) return showError("Add at least one column, or use Suggest columns.");
    if (!table) {
      $("table").focus();
      return showError("Give the new table a name.");
    }
    $("start").disabled = true;
    try {
      const reply = await post("", {
        columns: readColumns(),
        database: $("database").value,
        table,
        new_table: isNew,
      });
      location.href = reply.url;
    } catch (error) {
      showError(error.message);
      $("start").disabled = false;
    }
  });
}
