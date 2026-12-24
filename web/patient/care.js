"use strict";
(() => {
  const $ = (id) => document.getElementById(id),
    el = (tag, text = "", cls = "") => {
      const e = document.createElement(tag);
      e.textContent = text;
      e.className = cls;
      return e;
    };
  let me = null,
    state = null,
    selected = "",
    replacement = "",
    expiry = 0,
    pending = false;
  const date = (sec) => new Date(sec * 1000).toLocaleString();
  function note(text = "", bad = false) {
    $("status").textContent = text;
    $("status").className = bad ? "error" : "";
  }
  function hideSecret() {
    $("issued").hidden = true;
    $("token").value = "";
    $("secret").value = "";
  }
  function lock() {
    clearTimeout(expiry);
    me = state = null;
    $("cloud-result").textContent = "";
    $("cloud-check").hidden = true;
    selected = replacement = "";
    hideSecret();
    $("editor").close();
    $("draft").reset();
    $("invite").reset();
    $("find").value = "";
    for (const id of [
      "members",
      "history",
      "detail",
      "list",
      "who",
      "preview",
      "summary",
      "errors",
    ])
      $(id).replaceChildren();
    $("logout").hidden = $("desk").hidden = $("history").hidden = true;
    $("access").hidden = false;
  }
  const errors = {
    check_later: "Wait one minute between connection checks.",
    invalid_input:
      "Check lengths, phrases and examples. Only plain educational text without doses, instructions or personal details is accepted.",
    stale_revision: "This version changed. Refresh before continuing.",
    retest_against_current_policy:
      "The library changed. A clinician must rerun the tests before approval.",
    approval_required_or_stale: "The approval is missing or stale. Run tests and review again.",
    review_source_and_scope: "Confirm you checked the source and wording first.",
  };
  async function request(path, body) {
    const headers = {};
    if (me) headers["X-Disha-View"] = me.view;
    if (body) headers["Content-Type"] = "application/json";
    const resp = await fetch("/api/care/" + path, {
      headers,
      cache: "no-store",
      method: body ? "POST" : "GET",
      body: body ? JSON.stringify(body) : undefined,
    });
    const r = await resp.json();
    if (!resp.ok) {
      if (resp.status === 401) lock();
      throw Error(
        resp.status === 401
          ? "Sign in again to continue."
          : errors[r.detail] || String(r.detail || "Request failed").replaceAll("_", " "),
      );
    }
    if (!me && path !== "me") throw Error("Session ended.");
    return r;
  }
  function run(fn) {
    return async (e) => {
      e?.preventDefault();
      if (pending) return;
      pending = true;
      note("Working…");
      $("errors").textContent = "";
      const btn = e?.currentTarget;
      if (btn?.tagName === "BUTTON") btn.disabled = true;
      try {
        await fn();
        if ($("status").textContent === "Working…") note();
      } catch (error) {
        const msg =
          error.name === "NotAllowedError"
            ? "Device verification cancelled or unavailable."
            : error.message;
        note(msg, true);
        if ($("editor").open) $("errors").textContent = msg;
      } finally {
        pending = false;
        if (btn) btn.disabled = false;
      }
    };
  }
  const button = (label, action, cls = "") => {
    const b = el("button", label, cls);
    b.type = "button";
    b.onclick = run(action);
    return b;
  };
  function issue(out) {
    hideSecret();
    if (out.invitation) {
      $("token").value = out.invitation;
      $("issued").hidden = false;
      $("token").select();
      setTimeout(() => {
        if ($("token").value === out.invitation) hideSecret();
      }, 90000);
    }
  }
  async function refresh() {
    $("history").hidden = true;
    if (me.role === "admin") {
      const { members } = await request("members");
      $("members").replaceChildren(el("h2", "Accounts"));
      for (const m of members) {
        const box = el("div", "", "item"),
          row = el("div", "", "row");
        box.append(
          el("b", m.alias),
          el(
            "small",
            m.role +
              " · " +
              m.status +
              (m.status === "invited" ? " · expires " + date(m.until) : ""),
          ),
        );
        if (m.id !== me.id) {
          for (const [action, label] of [
            ["signout", "Sign out all devices"],
            ["reissue", "Reset passkey"],
            ["disable", "Disable"],
          ]) {
            if (
              (action === "signout" && m.status !== "active") ||
              (action === "disable" && m.status === "disabled")
            )
              continue;
            row.append(
              button(
                label,
                async () => {
                  if (!confirm(label + " for " + m.alias + "? All active sessions will end."))
                    return;
                  const out = await request("manage", {
                    id: m.id,
                    generation: m.generation,
                    action,
                  });
                  issue(out);
                  await refresh();
                  if (out.invitation) $("token").scrollIntoView();
                },
                action === "disable" ? "danger" : "",
              ),
            );
          }
          box.append(row);
        }
        $("members").append(box);
      }
      return;
    }
    state = await request("library");
    $("summary").textContent =
      state.active.length +
      " active · Release " +
      state.epoch +
      " · Only published, current content can reach a patient.";
    $("action").replaceChildren(...state.actions.map((o) => new Option(o.label, o.id)));
    if (!state.changes.some((d) => d.id === selected)) selected = state.changes[0]?.id;
    render();
  }
  function render() {
    const list = $("list"),
      panel = $("detail"),
      filter = $("find").value.toLowerCase();
    list.replaceChildren();
    for (const d of state.changes) {
      const status = state.active.includes(d.id)
        ? "active"
        : d.stage === "published"
          ? "expired"
          : d.stage;
      if (!(d.spec.title + " " + status + " " + d.spec.kind).toLowerCase().includes(filter))
        continue;
      const b = button(d.spec.title, () => {
        selected = d.id;
        render();
      });
      b.append(el("small", d.spec.kind + " · " + status));
      b.setAttribute("aria-current", String(selected === d.id));
      list.append(b);
    }
    const d = state.changes.find((x) => x.id === selected);
    if (!d) {
      panel.replaceChildren(
        el("h2", "No drafts yet"),
        el(
          "p",
          "A clinician can draft a rule or a reviewed topic here. A second account reviews the test results and decides whether to publish.",
        ),
      );
      return;
    }
    const s = d.spec,
      e = d.evidence,
      active = state.active.includes(d.id),
      row = el("div", "", "row");
    panel.replaceChildren(
      el(
        "span",
        active ? "Live in patient app" : d.stage === "published" ? "Expired" : d.stage,
        "badge",
      ),
      el("h2", s.title),
      el("small", d.alias + " · " + date(d.created) + " · " + d.id.slice(0, 8)),
      el("blockquote", s.answer || state.actions.find((a) => a.id === s.action)?.reply),
    );
    const info = el("dl");
    for (const [key, value] of [
      ["Source", s.source + " · " + s.edition],
      ["Language", s.language],
      ["Expires", date(d.created + s.days * 86400)],
      ["Matches", s.phrases.join(" / ")],
      ["Excludes", s.exclusions.join(" / ") || "None"],
      ["Should match", s.example],
      ["Should keep original reply", s.near_miss],
      ["Replaces", s.replaces?.slice(0, 8)],
      ["Decision note", e.reason],
    ]) {
      if (value) info.append(el("dt", key), el("dd", value));
    }
    panel.append(info);
    for (const k of ["test", "shadow"]) {
      const r = e[k];
      if (!r) continue;
      const results = el("details"),
        n = r.rows.filter((x) => x.passed).length;
      results.append(
        el(
          "summary",
          (k === "test" ? "Patient checks" : "Simulated shadow") +
            " · " +
            n +
            "/" +
            r.rows.length +
            (r.passed ? " passed" : " · blocked"),
        ),
      );
      if (r.protected)
        results.append(
          el(
            "p",
            r.protected +
              " additional communication scenarios · " +
              (r.studio_passed ? "passed" : "blocked"),
          ),
        );
      for (const error of r.errors) results.append(el("p", error, "danger"));
      for (const rec of r.rows)
        results.append(
          el(
            "div",
            (rec.passed ? "✓ " : "✕ ") +
              rec.case +
              " · " +
              rec.channel +
              " · " +
              rec.before +
              " → " +
              rec.after,
            rec.passed ? "item" : "item danger",
          ),
        );
      results.open = !r.passed;
      panel.append(results);
    }
    if (e.reviewed_at) panel.append(el("small", "Independently approved " + date(e.reviewed_at)));
    const votes = state.feedback.filter((x) => x.release === d.id);
    const counts = state.deliveries.filter((x) => x.version === d.id);
    if (counts.length || active)
      panel.append(
        el(
          "p",
          "Answers in 7 days · " +
            (counts.map((x) => x.count + " " + x.channel).join(" · ") || "None yet"),
        ),
      );
    if (votes.length)
      panel.append(
        el(
          "p",
          "Patient ratings · " +
            votes.map((v) => v.reason.replaceAll("_", " ") + " " + v.count).join(" · "),
        ),
      );
    const consent = el("input");
    consent.type = "checkbox";
    function step(op, label, cls = "primary") {
      row.append(
        button(
          label,
          async () => {
            let reason = "";
            if (["withdraw", "reject", "rollback"].includes(op)) {
              reason = prompt("Give a short reason for the history. Omit personal information.");
              if (!reason) return;
            }
            if (
              op === "publish" &&
              !confirm("Publish to patient chat and voice for all enrolled accounts?")
            )
              return;
            if (op === "test") note("Running isolated conversations. This can take a minute…");
            const out = await request("transition", {
              id: d.id,
              revision: d.revision,
              op,
              reason,
              reviewed: consent.checked,
            });
            await refresh();
            note("Version " + d.id.slice(0, 8) + " · " + out.stage, out.stage === "blocked");
          },
          cls,
        ),
      );
    }
    if (me.role === "clinician") {
      if (!["published", "rejected", "withdrawn", "superseded"].includes(d.stage))
        step("test", "Run tests");
      row.append(button(active ? "Draft replacement" : "Edit as new draft", () => edit(d)));
    } else if (active) {
      if (e.previous && e.epoch === state.epoch) step("rollback", "Restore previous version");
      step("withdraw", "Withdraw now", "danger");
    } else if (!["published", "rejected", "withdrawn", "superseded"].includes(d.stage)) {
      if (d.stage === "tested") {
        const label = el("label", "I checked the source, wording, scope and test results.");
        label.prepend(consent);
        panel.append(label);
        step("approve", "Approve");
      }
      if (d.stage === "approved") step("shadow", "Run shadow test");
      if (d.stage === "shadowed") step("publish", "Publish");
      step("reject", "Reject", "danger");
    }
    panel.append(document.createElement("hr"), row);
  }
  function choose() {
    const edu = $("kind").value === "education";
    $("education").hidden = !edu;
    $("answer").required = edu;
    $("rule").hidden = edu;
    $("language").options[2].disabled = edu;
    if (edu && $("language").value === "all") $("language").value = "en";
    $("preview").textContent = state.actions.find((a) => a.id === $("action").value)?.reply || "";
  }
  const fields = [
    "kind",
    "title",
    "language",
    "phrases",
    "exclusions",
    "example",
    "near_miss",
    "answer",
    "action",
    "source",
    "edition",
    "days",
  ];
  function edit(d) {
    $("draft").reset();
    $("errors").textContent = "";
    replacement = d
      ? state.active.includes(d.id)
        ? d.id
        : state.active.includes(d.spec.replaces)
          ? d.spec.replaces
          : ""
      : "";
    $("kind").disabled = !!replacement;
    $("editorTitle").textContent = replacement ? "Draft a replacement" : "New draft";
    if (d)
      for (const k of fields) {
        const v = d.spec[k];
        if (v) $(k).value = Array.isArray(v) ? v.join("\n") : v;
      }
    choose();
    $("editor").showModal();
  }
  $("kind").onchange = $("action").onchange = choose;
  $("new").onclick = () => edit();
  $("cancel").onclick = () => $("editor").close();
  $("draft").onsubmit = run(async () => {
    const data = { replaces: replacement };
    for (const k of fields) data[k] = $(k).value.trim();
    data.days = Number(data.days);
    for (const k of ["phrases", "exclusions"])
      data[k] = data[k]
        .split(/\r?\n/)
        .map((v) => v.trim())
        .filter(Boolean);
    if (data.kind === "rule") data.answer = "";
    else data.action = "";
    const result = await request("draft", data);
    selected = result.id;
    $("editor").close();
    await refresh();
    note("Draft saved. Run tests before independent review.");
  });
  $("invite").onsubmit = run(async () => {
    issue(await request("invite", { role: $("role").value, alias: $("alias").value.trim() }));
    $("alias").value = "";
    await refresh();
  });
  $("find").oninput = () => {
    if (state) render();
  };
  $("hide").onclick = hideSecret;
  $("test-chat").onclick = run(async () => {
    $("cloud-result").textContent = "";
    const response = await request("connection", {});
    const labels = {
      connected: "Cloudflare chat responded. Test transcription separately in the patient app.",
      limited: "The account or server limit was reached. Check Cloudflare usage.",
      credentials: "Check the account ID and Workers AI token permissions in Render.",
      unavailable: "Cloudflare did not respond successfully. Check service status and retry later.",
      unexpected_reply: "The AI reply could not be verified. Check the configured model.",
    };
    $("cloud-result").textContent =
      (response.storage === "postgresql" ? "PostgreSQL connected. " : "") +
      (labels[response.chat] || "No chat result confirmed.");
  });
  $("refresh").onclick = run(async () => {
    hideSecret();
    await refresh();
  });
  $("audit").onclick = run(async () => {
    const box = $("history");
    if (!box.hidden) {
      box.hidden = true;
      return;
    }
    const { events } = await request("audit");
    box.replaceChildren(el("h2", "Recent actions"));
    for (const v of events)
      box.append(
        el(
          "div",
          date(v.at) + " · " + v.alias + " · " + v.action + " · " + v.ref.slice(0, 8),
          "item",
        ),
      );
    box.hidden = false;
  });
  async function open() {
    me = await request("me");
    clearTimeout(expiry);
    expiry = setTimeout(
      () => {
        lock();
        note("Session expired. Sign in again.");
      },
      Math.max(0, me.expires_at * 1000 - Date.now()),
    );
    $("who").textContent = me.alias + " · " + me.role;
    $("access").hidden = true;
    $("desk").hidden = $("logout").hidden = false;
    $("library").hidden = me.role === "admin";
    $("admin").hidden = me.role !== "admin";
    $("cloud-check").hidden = me.role !== "admin" || !me.workers_ai;
    $("new").hidden = me.role !== "clinician";
    $("page").textContent = me.role === "admin" ? "Manage access" : "Content library";
    await refresh();
  }
  $("enroll").onclick = run(async () => {
    const v = $("secret").value.trim();
    hideSecret();
    if (!v) throw Error("Enter your invitation.");
    await window.dishaPasskey("staff", v);
    note("Passkey created. Sign in to continue.");
    $("login").focus();
  });
  $("login").onclick = run(async () => {
    await window.dishaPasskey("staff");
    await open();
  });
  $("logout").onclick = run(async () => {
    try {
      await request("logout", {});
    } finally {
      lock();
    }
  });
  window.addEventListener("pagehide", lock);
  window.addEventListener("pageshow", (e) => {
    if (e.persisted) location.reload();
  });
  open().catch(() => lock());
})();
