/* Patient-bound overview; never requests another subject or invents plan entries. */
(() => {
  "use strict";
  window.DishaDashboard = function (api, tell, onError, onActive) {
    const $ = (s) => document.getElementById(s);
    let epoch = 0,
      remembered = false,
      key = null;
    let feedbackToken = null,
      profileVersion = null;
    let localPlan = null;
    $("device-zone").onclick = () => {
      const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
      if (!zone) {
        tell("Enter your time zone manually.", true);
        return;
      }
      $("zone").value = zone;
      tell(
        "Review the new time zone and save your preferences. Existing reminder times stay in their own time zone.",
      );
    };
    function showHistory(data) {
      const list = $("changes");
      list.replaceChildren();
      $("changes-fold").hidden = !data.memory_allowed;
      $("changes-info").textContent = "";
      if (!data.memory_allowed) return;
      for (const row of data.memory_history || []) {
        const li = document.createElement("li"),
          title = document.createElement("strong"),
          meta = document.createElement("span");
        const field = row.field.replaceAll("_", " ");
        title.textContent = field[0].toUpperCase() + field.slice(1) + " " + row.change_kind;
        const day = new Date(row.changed_at * 1000).toLocaleString(undefined, {
          timeZone: data.timezone,
          dateStyle: "medium",
          timeStyle: "short",
        });
        meta.textContent = day + " · " + row.channel + " · revision " + row.revision;
        li.append(title, meta);
        list.append(li);
      }
      $("changes-info").textContent = list.children.length
        ? "Up to 50 recent preference changes. Times in " +
          data.timezone +
          ". Earlier values are not kept here."
        : "No recent preference changes. Confirm a preference in chat, a call or the form to see its history.";
    }
    function noteRow(row) {
      const li = document.createElement("li");
      const span = document.createElement("span");
      span.textContent = [row.local_date, row.kind, row.channel, row.note]
        .filter(Boolean)
        .join(" · ");
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "Remove note";
      remove.className = "quiet";
      remove.onclick = async () => {
        if (
          !onActive() ||
          remove.disabled ||
          !window.confirm(
            "Remove this note from your journal and future recall? This cannot be undone here.",
          )
        )
          return;
        remove.disabled = true;
        try {
          const result = await api("/checkins/remove", {
            event_id: row.id,
            expected_created_at: row.at,
            confirm: true,
          });
          if (!result.removed) throw new Error("Removal could not be confirmed.");
          li.remove();
          await load($("month").value, false);
          if (onActive()) tell("Your note was removed.");
        } catch (error) {
          remove.disabled = false;
          if (error.name !== "AbortError") onError(error);
        }
      };
      li.append(span, remove);
      return li;
    }
    watch($("copy-plan"), async () => {
      if (!localPlan?.day || !remembered) return;
      const origin = $("origin").value;
      await api("/plans", {
        origin,
        local_date: localPlan.day,
        items: $("foods")
          .value.split(",")
          .map((s) => s.trim()),
        expected_revision: localPlan.revisions[origin] || 0,
        confirm: true,
      });
      $("foods").value = "";
      await load();
      tell("Dinner copy saved. Check the current plan above.");
    });
    const history = document.createElement("section");
    $("onboard").prepend(history);
    function memoryDetails(d) {
      profileVersion = d.profile_version;
      history.replaceChildren();
      for (const [field, m] of Object.entries(d.memory_fields || {})) {
        const p = document.createElement("p");
        p.className = "hint";
        const date = (t) => new Date(t * 1000).toLocaleDateString();
        p.textContent =
          field.replaceAll("_", " ") +
          " · " +
          m.channel +
          (m.confirmed_at ? " · " + date(m.confirmed_at) + " · revision " + m.revision : "");
        if (m.state === "current" && m.expires_at) p.append(" · review by " + date(m.expires_at));
        if (m.state !== "current") {
          const box = document.createElement("input"),
            label = document.createElement("label");
          box.type = "checkbox";
          box.value = field;
          label.className = "check";
          label.append(
            box,
            "Confirm this " + m.state + " detail is current, or edit the field below.",
          );
          p.append(label);
        }
        history.append(p);
      }
    }
    function resetFeedback() {
      feedbackToken = null;
      $("plan-question").hidden = true;
      $("plan-question").setAttribute("aria-expanded", "false");
      $("plan-confirm").hidden = true;
      $("plan-update").textContent = "";
    }
    function hideOldPlan(message) {
      resetFeedback();
      $("plan-content").textContent = message;
      $("plan-evidence").hidden = true;
      $("plan-evidence").querySelector("ul").replaceChildren();
    }
    $("plan-question").onclick = () => {
      if (!onActive() || !feedbackToken) return;
      $("plan-confirm").hidden = false;
      $("plan-question").setAttribute("aria-expanded", "true");
      $("plan-no").focus();
    };
    $("plan-no").onclick = () => {
      $("plan-confirm").hidden = true;
      $("plan-question").setAttribute("aria-expanded", "false");
      $("plan-question").focus();
    };
    $("plan-yes").onclick = async () => {
      if (!onActive() || !feedbackToken) return;
      const token = feedbackToken,
        b = $("plan-yes");
      if (b.disabled) return;
      b.disabled = true;
      $("plan-no").disabled = true;
      try {
        await api("/plan-feedback", { confirmed: true, observed_revision_token: token });
        if (!onActive()) return;
        hideOldPlan("This plan is on hold for review.");
        $("plan-update").textContent =
          "Your concern was recorded. Staff must review a newer official record before a plan can be shown again.";
        $("plan-update").focus();
      } catch (e) {
        if (!onActive() || e.name === "AbortError") return;
        if (e.http === 409) {
          hideOldPlan("Checking the latest plan…");
          await load();
          if (onActive()) tell("The plan changed. Check the latest version before flagging it.");
        } else onError(e);
      } finally {
        b.disabled = false;
        $("plan-no").disabled = false;
      }
    };
    function clear() {
      resetFeedback();
      showHistory({ memory_allowed: false });
      $("week").hidden = $("paused").hidden = $("contact-off").hidden = true;
      $("begin").hidden = false;
      $("week-days").replaceChildren();
      $("week-total").textContent = "";
      epoch++;
      remembered = false;
      key = null;
      profileVersion = null;
      history.replaceChildren();
      localPlan = null;
      $("personal-plan").hidden = true;
      $("foods").value = "";
      $("plan-version").textContent = "";
      $("plan-content").textContent = "Looking for a current record…";
      $("plan-evidence").hidden = true;
      $("plan-evidence").querySelector("ul").replaceChildren();
      for (const k of ["day-label", "progress", "due"]) $(k).textContent = "";
      $("due").hidden = true;
      $("journal-list").replaceChildren();
      for (const k of ["goal", "routine", "food", "activity", "entry-note", "month"])
        $(k).value = "";
      $("zone").value = $("schedule-zone").value = "Asia/Kolkata";
      $("schedule-on").checked = $("memory").checked = false;
      $("schedule-time").value = "09:00";
      $("entry-kind").selectedIndex = $("schedule-topic").selectedIndex = 0;
      for (const d of document.querySelectorAll("#before details")) d.open = false;
    }
    function watch(el, fn) {
      el.addEventListener("submit", async (e) => {
        e.preventDefault();
        const b = el.querySelector("button");
        if (b.disabled) return;
        b.disabled = true;
        try {
          await fn();
        } catch (err) {
          if (err.name !== "AbortError") onError(err);
        } finally {
          b.disabled = false;
        }
      });
    }
    function week(data) {
      const list = $("week-days");
      list.replaceChildren();
      $("week").hidden = !data;
      if (!data) return;
      $("week-total").textContent =
        data.total +
        " " +
        (data.total === 1 ? "entry" : "entries") +
        " on " +
        data.days +
        (data.days === 1 ? " day" : " days");
      const day = new Date(data.from + "T00:00:00Z");
      for (let i = 0; i < 7; i++) {
        const date = day.toISOString().slice(0, 10),
          has = data.dates.includes(date),
          li = document.createElement("li");
        li.textContent = day.toLocaleDateString("en-IN", { weekday: "short", timeZone: "UTC" });
        li.classList.toggle("logged", has);
        li.setAttribute("aria-label", date + (has ? " · note saved" : " · no notes"));
        const badge = document.createElement("span");
        badge.textContent = has ? "✓" : String(day.getUTCDate());
        li.append(badge);
        list.append(li);
        day.setUTCDate(day.getUTCDate() + 1);
      }
    }
    $("resume-contact").onclick = async () => {
      if (
        !onActive() ||
        !window.confirm("Allow new check-ins? No reminder or outbound call will be started.")
      )
        return;
      const b = $("resume-contact");
      b.disabled = true;
      try {
        await api("/preferences", { scope: "contact", allowed: true });
        await load();
        tell("Check-ins are available again.");
      } catch (e) {
        if (e.name !== "AbortError") onError(e);
      } finally {
        b.disabled = false;
      }
    };
    async function load(month = "", reset = true) {
      resetFeedback();
      const n = ++epoch;
      let d;
      try {
        d = await api("/dashboard" + (month ? "?month=" + encodeURIComponent(month) : ""));
      } catch (e) {
        if (n === epoch && onActive()) {
          $("plan-content").textContent =
            "The current plan could not be loaded. Disha won’t guess.";
          if (e.name !== "AbortError") onError(e);
        }
        return;
      }
      if (n !== epoch || !onActive()) return;
      const plan = d.plan || {},
        prof = d.profile || {},
        sch = d.schedule || {},
        prog = d.progress || {};
      $("day-label").textContent = [d.today, d.timezone].filter(Boolean).join(" · ");
      $("plan-content").textContent =
        typeof plan.text === "string" && plan.text.length
          ? plan.text
          : "There is no verified plan here for today.";
      const ev = Array.isArray(plan.evidence) ? plan.evidence : [];
      $("plan-evidence").hidden = !ev.length;
      const ul = $("plan-evidence").querySelector("ul");
      ul.replaceChildren();
      for (const r of ev) {
        const li = document.createElement("li");
        li.textContent = r.source + " · revision " + r.revision;
        ul.append(li);
      }
      if (
        plan.status === "current" &&
        typeof plan.feedback_token === "string" &&
        plan.feedback_token.length
      ) {
        feedbackToken = plan.feedback_token;
        $("plan-question").hidden = false;
      }
      remembered = d.memory_allowed === true;
      showHistory(d);
      localPlan =
        d.synthetic === false && remembered && !d.routine_paused && !d.contact_off ? plan : null;
      $("personal-plan").hidden = !localPlan?.day;
      if (localPlan?.day)
        $("plan-version").textContent =
          localPlan.day +
          " · " +
          d.timezone +
          " · Coach revision " +
          (plan.revisions.coach || 0) +
          " · App revision " +
          (plan.revisions.app || 0);
      week(d.week);
      $("paused").hidden = !d.routine_paused;
      $("contact-off").hidden = !d.contact_off;
      $("begin").hidden = !!d.contact_off;
      if (reset) {
        $("goal").value = prof.goal || "";
        $("routine").value = prof.routine || "";
        $("food").value = prof.food || "";
        $("activity").value = prof.activity_constraint || "";
        $("memory").checked = remembered;
        $("zone").value = $("schedule-zone").value = d.timezone || "Asia/Kolkata";
        $("schedule-on").checked = sch.enabled === true;
        $("schedule-time").value = sch.time || "09:00";
        $("schedule-zone").value = sch.timezone || d.timezone || "Asia/Kolkata";
      }
      if (reset) {
        $("schedule-topic").value = sch.topic || "any";
        memoryDetails(d);
      }
      $("due").hidden = !sch.due_now;
      $("due").textContent = sch.due_now
        ? "Your " +
          (sch.topic !== "any" ? sch.topic + " " : "") +
          "check-in window is open. Start a conversation whenever you’re ready."
        : "";
      $("month").value = d.month || month;
      $("progress").textContent =
        String(prog.total ?? 0) +
        " journal entries on " +
        String(prog.days_with_entries ?? 0) +
        " days. This is an activity count, not a health score.";
      $("journal-list").replaceChildren(...(d.entries || []).map(noteRow));
    }
    $("save-memory").onclick = async () => {
      const b = $("save-memory");
      if (b.disabled) return;
      b.disabled = true;
      try {
        const v = $("memory").checked;
        if (
          !v &&
          remembered &&
          !window.confirm(
            "Turn off memory and remove saved preferences, personal dinner copies, journal entries and reminders?",
          )
        )
          return;
        await api("/preferences", { scope: "memory", allowed: v });
        if (!v) {
          $("foods").value = "";
          $("entry-note").value = "";
        }
        tell(v ? "Memory permission enabled." : "Memory permission turned off.");
        await load();
      } catch (e) {
        if (e.name !== "AbortError") onError(e);
      } finally {
        b.disabled = false;
      }
    };
    watch($("onboard"), async () => {
      if (!remembered) throw new Error("Save your memory choice before saving a profile.");
      await api("/onboarding", {
        goal: $("goal").value.trim(),
        routine: $("routine").value.trim(),
        food: $("food").value.trim(),
        activity_constraint: $("activity").value.trim(),
        timezone: $("zone").value.trim(),
        expected_version: profileVersion,
        reconfirm: [...history.querySelectorAll("input:checked")].map((el) => el.value),
        confirm: true,
      });
      tell("Your preferences were saved.");
      await load();
    });
    watch($("schedule-form"), async () => {
      if ($("schedule-on").checked && !remembered)
        throw new Error("Save your memory choice before enabling a reminder.");
      await api("/schedule", {
        enabled: $("schedule-on").checked,
        time: $("schedule-time").value,
        timezone: $("schedule-zone").value.trim(),
        window_minutes: 60,
        topic: $("schedule-topic").value,
      });
      tell("Your in-app reminder choice was saved.");
      await load();
    });
    watch($("entry-form"), async () => {
      if (!remembered) throw new Error("Save your memory choice before adding a journal entry.");
      const note = $("entry-note").value.trim(),
        kind = $("entry-kind").value;
      if (!note) throw new Error("Write a short fictional note first.");
      const sig = kind + "|" + note;
      if (key?.sig !== sig)
        key = {
          sig,
          id:
            globalThis.crypto.randomUUID?.() ||
            "entry-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2),
        };
      await api("/checkins", { event_id: key.id, kind, note, confirm: true });
      key = null;
      $("entry-note").value = "";
      tell("Your entry was recorded.");
      await load($("month").value, false);
    });
    watch($("month-form"), async () => {
      await load($("month").value, false);
    });
    return { load, clear, memoryEnabled: () => remembered };
  };
})();
