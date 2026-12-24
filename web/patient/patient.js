/* Patient-only client. No analytics, remote resources, token storage, or background recording. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const E = (tag, text, cls) => {
    const n = document.createElement(tag);
    if (text !== undefined) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  };
  const S = {
    me: null,
    id: null,
    v: 0,
    epoch: 0,
    busy: false,
    lastReply: "",
    attempt: null,
    voice: null,
    rec: new window.DishaRecorder(),
    clip: null,
    clipUrl: null,
    mediaEpoch: 0,
    source: "none",
    sendController: new AbortController(),
    speechController: null,
    providerAvailable: false,
    providerEpoch: null,
    clipSeconds: 0,
    localVoice: null,
    activeSpeech: null,
    savedText: "",
    isRecording: false,
    micPending: false,
  };
  function tell(msg = "", error = false) {
    $("notice").textContent = msg;
    $("notice").classList.toggle("error", error);
  }
  function errMsg(err) {
    if (["ai_busy", "ai_unavailable"].includes(err.code))
      return "Cloudflare AI is busy or the free allowance is used up. Type instead. No recording was saved as a message.";
    if (err.code === "possible_urgent_signal_use_conversation_not_diary")
      return "This may need urgent attention. Nothing was saved. If someone is in immediate danger, call local emergency services now. Disha cannot call for you.";
    if (["encounter_voice_budget_reached", "daily_voice_budget_reached"].includes(err.code))
      return "The Sarvam clip limit was reached. Choose server transcription or type instead.";
    if (err.code === "no_speech_detected")
      return "I couldn’t make out the words. Try a short phrase or type your message.";
    if (err.code === "voice_paused")
      return "Voice is paused after a safety concern. Check the safety message. Disha cannot call for help.";
    if (err.code === "unknown_timezone") return "Enter a valid time zone such as Asia/Kolkata.";
    if (err.code === "memory_consent_required")
      return "Turn on memory in My preferences before saving a note.";
    if (err.code === "profile_changed")
      return "These preferences changed in another visit. Refresh to review the current version before saving.";
    if (err.code === "plan_changed")
      return "A newer dinner copy exists. Refresh before making a correction.";
    if (err.code === "proposal_expired")
      return "This suggestion is out of date. Send your current wording to review a new one.";
    if (err.name === "NotAllowedError")
      return "Microphone access was not granted. You can type instead.";
    if (err.name === "NotFoundError") return "No microphone is available. You can type instead.";
    if (err.http === 401)
      return "This sign-in has expired or the code was not accepted. Sign in again.";
    if (err.http === 403) return "This check-in is not permitted. No action was confirmed.";
    if (err.http === 409)
      return "The conversation changed. End this check-in and start a new one before sending a different message.";
    if (err.http === 422 || err.http === 400)
      return "That input was not accepted. Check the words or record another short clip.";
    if (err.code === "speech_unavailable")
      return "Voice recognition is temporarily unavailable. Nothing was sent to chat. Type instead or retry the call in a minute.";
    if (err.http === 429) return "The service is busy. Wait a moment before retrying.";
    if (err.http >= 500) return "The service is temporarily unavailable. No result was confirmed.";
    return err.message || "Could not complete that step.";
  }
  async function api(path, body, opts = {}) {
    const epoch = S.epoch;
    let r;
    const init = {
      method: body === undefined ? "GET" : "POST",
      credentials: "same-origin",
      cache: "no-store",
      referrerPolicy: "same-origin",
      signal: opts.signal || S.sendController.signal,
      headers: { Accept: "application/json", ...(opts.headers || {}) },
    };
    if (S.me?.view_id) init.headers["X-Disha-View"] = S.me.view_id;
    if (body !== undefined) {
      if (body instanceof Blob) {
        init.body = body;
        init.headers["Content-Type"] = "audio/wav";
      } else {
        init.body = JSON.stringify(body);
        init.headers["Content-Type"] = "application/json";
      }
    }
    if (typeof AbortSignal.any === "function" && typeof AbortSignal.timeout === "function") {
      const limit = ["/dialogue-capabilities", "/dialogue-consent"].includes(path)
        ? 1200
        : path === "/me" || S.me?.workers_ai
          ? 90000
          : S.me?.live
            ? 45000
            : path === "/turn"
              ? 12000
              : 25000;
      init.signal = AbortSignal.any([init.signal, AbortSignal.timeout(limit)]);
    }
    try {
      r = await fetch("/api/patient" + path, init);
    } catch (e) {
      if (e.name === "AbortError") throw e;
      throw new Error("Couldn’t reach Disha. Check the connection and try again.");
    }
    let d;
    try {
      d = await r.json();
    } catch (e) {
      if (e.name === "AbortError") throw e;
      if (r.ok) throw new Error("No readable reply was confirmed. Try that step again.");
      d = {};
    }
    if (epoch !== S.epoch) throw new DOMException("Session changed", "AbortError");
    if (!r.ok) {
      const e = new Error("Could not complete that step.");
      e.http = r.status;
      e.code = d.detail;
      if (r.status === 401 && S.me) {
        S.me = null;
        wipeConversation();
        show("entry");
        $("login-status").textContent = errMsg(e);
      }
      throw e;
    }
    return d;
  }
  const dashboard = window.DishaDashboard(
    api,
    tell,
    (e) => tell(errMsg(e), true),
    () => !!S.me && !$("before").hidden,
  );
  function guard(el, fn) {
    return async (e) => {
      e?.preventDefault?.();
      if (el.disabled) return;
      el.disabled = true;
      try {
        await fn();
      } catch (err) {
        if (err.name !== "AbortError") tell(errMsg(err), true);
      } finally {
        el.disabled = false;
      }
    };
  }
  let qualityEpoch = 0;
  function resetQuality() {
    qualityEpoch++;
    $("service-review").open = false;
    $("quality-values").replaceChildren();
    $("quality-status").textContent = "";
    $("quality-refresh").disabled = false;
  }
  async function readQuality() {
    if (!S.me?.live || !$("service-review").open || $("before").hidden) return;
    const request = ++qualityEpoch;
    const button = $("quality-refresh");
    const list = $("quality-values");
    button.disabled = true;
    list.replaceChildren();
    $("quality-status").textContent = "Reading service counters…";
    try {
      const data = await api("/quality");
      if (request !== qualityEpoch) return;
      const stats = data.since_restart || {};
      const counts = stats.counts || {};
      const memory = data.memory_7d || {};
      const row = (name, value) => list.append(E("dt", name), E("dd", String(value)));
      row("Conversation replies", counts.conversation || 0);
      row("Tool suggestions", counts.tool || 0);
      row("Unrecognized requests", counts.unknown || 0);
      row("Model errors or busy requests", (counts.failed || 0) + (counts.busy || 0));
      row("Discarded stale proposals", counts.stale || 0);
      row("Speech drafts flagged for review", counts.asr_review || 0);
      row("Speech processing errors", counts.asr_error || 0);
      row("Speech engine", stats.speech_status || "Unknown");
      row(
        "Model processing time, p95",
        stats.inference_samples ? (stats.inference_p95_ms / 1000).toFixed(2) + " s" : "No samples",
      );
      row("Confirmed memory lookups · 7 days", memory.retrieved || 0);
      row("Chat and voice handoffs · 7 days", memory.cross_channel || 0);
      row(
        "Expired or conflicting details · 7 days",
        (memory.expired || 0) + (memory.conflict || 0),
      );
      $("quality-status").textContent =
        "Counts start at the last server restart unless marked. Timing covers the most recent " +
        (stats.inference_samples || 0) +
        " model attempts and excludes speech and network time.";
    } catch (e) {
      if (request === qualityEpoch) $("quality-status").textContent = errMsg(e);
    } finally {
      if (request === qualityEpoch) button.disabled = false;
    }
  }
  $("service-review").ontoggle = () => {
    if ($("service-review").open) readQuality();
    else resetQuality();
  };
  $("quality-refresh").onclick = readQuality;
  function show(view) {
    resetQuality();
    $("service-review").hidden = view !== "before" || !S.me?.live || !!S.me?.team;
    $("understanding").textContent = S.me?.local_understanding
      ? "Multilingual understanding is on. A local model matches what you say to available tools. You choose what to save."
      : "Basic mode. Local multilingual understanding is not loaded.";
    if (S.me?.live)
      $("understanding").textContent =
        "Multilingual understanding is on. Disha uses AI for chat and voice and may make mistakes. The server uses up to two recent conversation turns for ten minutes. You choose what to save across visits.";
    $("cloud-choice").hidden = !S.me?.workers_ai;
    if (S.me?.workers_ai) {
      $("understanding").textContent =
        "Use fictional details only. Leave AI off for typed check-ins, saved details and reviewed topics. Enable it for conversation and voice. It can make mistakes and has a daily limit.";
      $("call-note").textContent =
        "Cloudflare transcribes each short clip. Review and correct it before sending. Replies use a compatible device voice. Avoid names and medical details.";
    }
    $("call").hidden = view !== "chat" || !S.me?.live || (S.me.workers_ai && !S.aiGrant);
    for (const k of ["entry", "before", "chat"]) {
      $(k).hidden = k !== view;
      $(k).inert = k !== view;
    }
    $("logout").hidden = !S.me;
    $("who").textContent = S.me?.display_name || "";
    tell();
    if (view === "chat") $("message").focus();
    else if (view === "before") {
      $("consent").focus({ preventScroll: true });
      dashboard.load();
    } else {
      dashboard.clear();
      ($("passkeys").hidden ? $("access") : $("pass-login")).focus();
    }
  }
  let playback = 0;
  function stopSpeak() {
    playback++;
    const synth = window.speechSynthesis;
    if (synth && S.activeSpeech) synth.cancel();
    S.activeSpeech = null;
    $("silence").disabled = true;
  }
  function voiceFor(text = "") {
    if (!window.speechSynthesis) return null;
    const language =
      /[\u0900-\u097f]|\b(?:aap|aapka|aapki|hoon|chahenge|chaahenge|kijiye|aapko|nahin|bataiye|kya)\b/i.test(
        text,
      )
        ? "hi"
        : /[\u0c00-\u0c7f]/.test(text)
          ? "te"
          : "en";
    const locals = speechSynthesis.getVoices().filter((v) => v.localService === true);
    return (
      locals.find((v) => v.lang?.toLowerCase() === language + "-in") ||
      locals.find((v) => v.lang?.toLowerCase().split("-")[0] === language) ||
      null
    );
  }
  function checkTTS() {
    S.localVoice = voiceFor();
    const enabled = !!S.localVoice;
    $("read").disabled = !enabled;
    if (!enabled) {
      $("read").checked = false;
      stopSpeak();
    }
    $("read-info").textContent = enabled
      ? "Uses an installed voice. Stop speaking or start recording to interrupt."
      : "No suitable on-device playback voice is available here. Replies remain readable.";
    $("replay").disabled = !$("read").checked || !S.lastReply || !voiceFor(S.lastReply);
  }
  if (window.speechSynthesis) {
    speechSynthesis.addEventListener("voiceschanged", checkTTS);
  }
  function speak(text) {
    if (!$("read").checked || !S.id) return;
    const v = voiceFor(text);
    if (!v) {
      tell("No installed voice for this language. The reply is displayed.");
      return;
    }
    stopSpeak();
    const u = new SpeechSynthesisUtterance(text);
    S.activeSpeech = u;
    u.voice = v;
    u.lang = v.lang;
    u.onend = u.onerror = () => {
      if (S.activeSpeech === u) {
        S.activeSpeech = null;
        $("silence").disabled = true;
      }
    };
    $("silence").disabled = false;
    speechSynthesis.speak(u);
  }
  $("read").onchange = () => {
    if (!$("read").checked) stopSpeak();
    checkTTS();
  };
  $("replay").onclick = () => speak(S.lastReply);
  $("silence").onclick = () => {
    if (hf.isActive()) hf.stop("Playback and hands-free stopped.");
    else stopSpeak();
  };
  function bubble(role, text, decision, play = true) {
    const box = E("article", undefined, "bubble" + (role === "You" ? " mine" : ""));
    box.append(E("small", role), E("p", text));
    if (decision?.language_assist === "local-e5")
      box.append(E("small", "Local language model · check my understanding"));
    if (decision?.language_assist === "qwen3")
      box.append(E("small", "AI response · check my understanding"));
    if (decision?.self_report) {
      box.append(
        E("small", "Your own words · " + decision.self_report.label),
        E("blockquote", decision.self_report.value),
      );
    }
    if (decision?.memory_source) {
      const m = decision.memory_source;
      box.append(
        E(
          "small",
          "Confirmed via " +
            m.channel +
            " · " +
            new Date(1000 * m.confirmed_at).toLocaleDateString() +
            (m.revision ? " · revision " + m.revision : ""),
        ),
      );
    }
    if (decision?.summary)
      box.append(
        E(
          "small",
          decision.summary.from +
            " – " +
            decision.summary.until +
            " · " +
            decision.summary.timezone,
        ),
      );
    if (["urgent", "crisis", "risk_check", "clarify_urgent"].includes(decision?.act)) {
      box.classList.add("hold");
      box.setAttribute("role", "alert");
    }
    if (Array.isArray(decision?.evidence) && decision.evidence.length) {
      const d = E("details"),
        u = E("ul");
      d.append(E("summary", "Where this came from"));
      for (const x of decision.evidence) {
        if (typeof x.source === "string")
          u.append(
            E(
              "li",
              x.source +
                (x.edition ? " · " + x.edition : "") +
                " · revision " +
                x.revision +
                (x.expires
                  ? " · review by " + new Date(x.expires * 1000).toLocaleDateString()
                  : ""),
            ),
          );
      }
      d.append(u);
      box.append(d);
    }
    $("log").append(box);
    box.scrollIntoView({ block: "nearest", behavior: "instant" });
    if (role === "Disha") {
      S.lastReply = play ? text : "";
      checkTTS();
      if (play && !document.hidden) speak(text);
    }
  }
  function showAlert(text = "") {
    $("alert").textContent = text;
    $("alert").hidden = !text;
  }
  function starters(decision) {
    const root = $("suggestions");
    root.replaceChildren();
    if (
      !S.id ||
      ["urgent", "crisis", "possible_urgent", "risk_check", "clarify_urgent"].includes(
        decision?.act,
      )
    )
      return;
    const options = decision?.confirm_lookup
      ? [
          ["Yes, check", "Yes"],
          ["No", "No"],
        ]
      : dashboard.memoryEnabled()
        ? [
            ["My goal", "What is my current goal?"],
            ["My week", "Show me my weekly summary"],
            ["Dinner", "What is for dinner?"],
          ]
        : [
            ["Dinner", "What is for dinner?"],
            ["Keeping notes", "How do I use my journal?"],
            ["Voice help", "How do I use voice input?"],
          ];
    if (decision?.act === "unknown") options.unshift(["Help", "How do check-in reminders work?"]);
    for (const [label, prompt] of options) {
      const b = E("button", label, "chip");
      b.type = "button";
      b.onclick = () => {
        const draft = $("message");
        if (draft.value.trim()) return draft.focus();
        stopSpeak();
        draft.value = prompt;
        draft.dispatchEvent(new Event("input"));
        draft.focus();
      };
      root.append(b);
    }
    if (S.me?.team && !decision?.confirm_lookup) {
      const browse = E("button", "Reviewed topics", "chip");
      browse.type = "button";
      browse.onclick = guard(browse, async () => {
        const items = await api("/topics");
        if (!browse.isConnected) return;
        root.replaceChildren();
        if (!items.topics.length)
          root.append(E("small", "No reviewed topics available right now."));
        for (const item of items.topics) {
          const pick = E("button", item.title, "chip");
          pick.type = "button";
          pick.onclick = () => {
            const draft = $("message");
            if (draft.value.trim()) return draft.focus();
            stopSpeak();
            draft.value = item.question;
            draft.dispatchEvent(new Event("input"));
            draft.focus();
          };
          root.append(pick);
        }
        const back = E("button", "Back", "chip");
        back.type = "button";
        back.onclick = () => starters(decision);
        root.append(back);
      });
      root.append(browse);
    }
  }
  function proposalOption(text, d, receipt) {
    const p = d.proposal,
      id = S.id,
      seq = S.v,
      profile = p.type === "profile";
    const pane = E("section", undefined, "preview"),
      note = E("blockquote", p.note);
    pane.append(E("small", profile ? "Your " + p.field : "Journal · " + p.kind));
    if (p.previous) pane.append(E("p", "Replaces “" + p.previous + "”", "hint"));
    const category = $("entry-kind").cloneNode(true);
    category.removeAttribute("id");
    category.setAttribute("aria-label", "Correct journal category");
    category.hidden = true;
    if (!profile) {
      category.value = p.kind;
      pane.append(category);
    }
    const toggle = E("button", "Check for journal entry", "quiet"),
      b = E("button", profile ? "Confirm preference" : "Confirm journal entry", "secondary");
    const cancel = E("button", "Skip", "quiet"),
      line = E("p", "Nothing saved yet.", "hint");
    line.setAttribute("role", "status");
    toggle.hidden = profile;
    note.hidden = b.hidden = !profile;
    toggle.onclick = () => {
      toggle.hidden = true;
      note.hidden = b.hidden = category.hidden = false;
      category.focus();
    };
    cancel.onclick = () => pane.replaceChildren(E("p", "Skipped. Nothing saved.", "hint"));
    b.onclick = guard(b, async () => {
      if (S.id !== id || seq !== S.v) return;
      cancel.disabled = true;
      try {
        const r = await api("/checkins/confirm", {
          session_id: id,
          event_id: receipt.event_id,
          text,
          confirm: true,
          ...(profile ? {} : { kind: category.value }),
        });
        if (r.saved !== true) throw new Error("Saving was not confirmed.");
        pane.replaceChildren(
          E(
            "p",
            profile ? "Saved to My preferences." : "Added to your journal as a self-report.",
            "hint",
          ),
        );
        pane.classList.remove("preview");
      } finally {
        cancel.disabled = false;
      }
    });
    pane.append(toggle, note, b, cancel, line);
    $("log").lastElementChild.append(pane);
    pane.scrollIntoView({ block: "nearest" });
  }
  function clearClip() {
    if (S.clipUrl) {
      URL.revokeObjectURL(S.clipUrl);
      S.clipUrl = null;
    }
    S.clip = null;
    S.clipSeconds = 0;
    $("provider-send").disabled = true;
    $("clip").pause();
    $("clip").removeAttribute("src");
    $("clip").load();
    $("record-panel").hidden = true;
  }
  function abortMedia(disable = false) {
    if (hf.isActive()) hf.stop("Hands-free stopped.");
    S.mediaEpoch++;
    S.speechController?.abort();
    S.speechController = null;
    call.stop();
    S.rec.stop(false);
    S.isRecording = S.micPending = false;
    clearClip();
    $("stop").hidden = true;
    $("mic").hidden = !!S.me?.live;
    $("mic").disabled = disable || S.source === "none";
    stopSpeak();
  }
  let pendingAssist = null,
    dialogueProvider = "none";
  async function revokeDialogue(id) {
    const p = pendingAssist;
    if (!p) return;
    p.cancelled = true;
    p.controller.abort();
    pendingAssist = null;
    try {
      await api("/dialogue-consent", { session_id: id, allowed: false });
    } catch {
      /* /end and /logout independently invalidate the grant. */
    }
  }
  $("dialogue-assist").onchange = () => {
    if (!$("dialogue-assist").checked && pendingAssist) revokeDialogue(S.id);
  };
  function resetDialogue() {
    $("local-model-check").hidden = true;
    dialogueProvider = "none";
    if (pendingAssist) {
      pendingAssist.cancelled = true;
      pendingAssist.controller.abort();
      pendingAssist = null;
    }
    $("dialogue-assist").checked = false;
    $("dialogue-assist").disabled = true;
    $("dialogue-option").hidden = true;
    $("dialogue-status").hidden = true;
    $("dialogue-status").textContent = "";
  }
  async function dialogueMode(known = null) {
    const id = S.id,
      stamp = S.epoch;
    resetDialogue();
    try {
      const d = known || (await api("/dialogue-capabilities"));
      if (stamp !== S.epoch || S.id !== id) return;
      const local = ["local-medgemma", "local-compatible"].includes(d.provider);
      if (local) {
        const name = d.provider === "local-medgemma" ? "Local MedGemma" : "Local language model";
        const states = {
          disabled: "off",
          configured: "configured; inference has not been verified",
          runtime_ready: "runtime ready; successful inference not yet verified",
          verified: "a local inference was verified",
          unavailable: "unavailable",
        };
        $("dialogue-status").textContent =
          name + ": " + (states[d.state] || "not verified") + ". You can chat without it.";
        $("dialogue-status").hidden = false;
      }
      if (d.enabled === true && d.provider === "local-medgemma" && d.state !== "verified")
        $("local-model-check").hidden = false;
      if (
        d.enabled !== true ||
        !["local-medgemma", "local-compatible", "openai"].includes(d.provider) ||
        ["disabled", "unavailable"].includes(d.state)
      )
        return;
      if (d.state !== "verified") return;
      dialogueProvider = d.provider;
      $("dialogue-label").textContent =
        d.provider === "local-medgemma"
          ? "Use local MedGemma for this check-in"
          : "Allow language help for this message only";
      $("dialogue-help").textContent = local
        ? "This uses the model on your server to recognize what your short fictional question is about. Your own model weights are required. No audio or conversation history is shared; it cannot change your records or make treatment decisions."
        : "OpenAI may receive a short fictional social phrase to identify its meaning. No medical details, audio or chat history are sent for this. Optional and separate from voice.";
      $("dialogue-option").hidden = false;
      $("dialogue-assist").disabled = false;
    } catch {
      /* Optional language help is off when unavailable. */
    }
  }
  $("local-model-check").onclick = guard($("local-model-check"), async () => {
    const stamp = S.epoch;
    if (!S.id) return;
    $("dialogue-status").textContent =
      "Testing the local model with a fixed sample, not your messages. First startup may take a while. You can still type.";
    try {
      const d = await api("/local-model-check", {});
      if (S.epoch !== stamp) return;
      await dialogueMode(d);
    } catch (e) {
      if (stamp !== S.epoch) return;
      $("dialogue-status").textContent =
        "The local test was not confirmed. Check the local model setup or continue without it.";
    }
  });
  let voiceDraft = false;
  function wipeConversation() {
    resetDialogue();
    voiceDraft = false;
    $("call-auto").checked = false;
    showAlert();
    $("suggestions").replaceChildren();
    $("compose").hidden = false;
    $("end").textContent = "End check-in";
    S.epoch++;
    S.sendController.abort();
    S.sendController = new AbortController();
    abortMedia(true);
    S.providerAvailable = false;
    S.providerEpoch = null;
    $("external-tools").hidden = true;
    $("provider-info").textContent = "";
    $("provider-consent").textContent = "Allow Sarvam for this check-in";
    S.id = null;
    S.v = 0;
    S.attempt = null;
    S.busy = false;
    S.lastReply = "";
    $("log").replaceChildren();
    $("message").value = "";
    $("typing").textContent = "";
    $("send").disabled = false;
    $("read").checked = false;
    $("allow-review").checked = false;
    $("allow-workers").checked = false;
    S.aiGrant = "";
    $("consent").checked = false;
    $("replay").disabled = true;
  }
  async function passkey(enroll) {
    const invite = $("invitation").value.trim();
    if (enroll && !invite) {
      $("login-status").textContent = "Enter your invitation first.";
      return;
    }
    $("invitation").value = "";
    $("login-status").textContent = "Confirm on your device…";
    try {
      const result = await window.dishaPasskey("patient", enroll ? invite : null);
      if (result.enrolled) {
        $("login-status").textContent = "Passkey created. Sign in to open your space.";
        $("invitation").closest("details").open = false;
        $("pass-login").focus();
        return;
      }
      S.me = await api("/me");
      $("login-status").textContent = "";
      show("before");
    } catch (e) {
      $("login-status").textContent =
        e.name === "NotAllowedError" ? "Passkey cancelled or unavailable. Try again." : e.message;
    }
  }
  $("pass-login").onclick = guard($("pass-login"), () => passkey(false));
  $("pass-create").onclick = guard($("pass-create"), () => passkey(true));
  $("signin").onsubmit = guard($("signin").querySelector("button"), async () => {
    if (!$("passkeys").hidden) return passkey(!!$("invitation").value.trim());
    const code = $("access").value.trim();
    if (!code) return;
    $("login-status").textContent = "Checking your code…";
    try {
      await api("/login", { access_code: code });
      S.me = await api("/me");
      $("access").value = "";
      $("login-status").textContent = "";
      show("before");
    } catch (e) {
      $("access").value = "";
      $("login-status").textContent = errMsg(e);
      $("access").focus();
    }
  });
  $("begin").onsubmit = guard($("begin").querySelector("button"), async () => {
    if (!$("consent").checked) return;
    const d = await api("/start", {
      consent: true,
      ...(S.me?.workers_ai ? { allow_workers_ai: $("allow-workers").checked } : {}),
      allow_review_excerpt: $("allow-review").checked,
    });
    if (typeof d.session_id !== "string" || !Number.isInteger(d.version))
      throw new Error("The server did not confirm a conversation. Please try again.");
    S.id = d.session_id;
    S.aiGrant = d.ai_grant || "";
    S.v = d.version;
    S.attempt = null;
    S.busy = false;
    show("chat");
    const greeting = typeof d.greeting === "string" ? d.greeting : d.greeting?.text;
    if (greeting) bubble("Disha", greeting);
    starters($("paused").hidden ? null : { act: "urgent" });
    checkTTS();
    await Promise.all([speechMode(), providerMode(), dialogueMode()]);
  });
  $("logout").onclick = guard($("logout"), async () => {
    // Stop recording and hide private content immediately, including on a slow connection.
    const view = S.me?.view_id;
    S.me = null;
    wipeConversation();
    show("entry");
    $("login-status").textContent = "Signing out…";
    try {
      await api("/logout", {}, view ? { headers: { "X-Disha-View": view } } : {});
      $("login-status").textContent = "Signed out.";
    } catch (e) {
      $("login-status").textContent =
        "Private view cleared. Server sign-out was not confirmed; close this browser session on a shared device.";
    }
  });
  $("end").onclick = guard($("end"), async () => {
    if (!S.id) return;
    const id = S.id;
    abortMedia(true);
    await revokeDialogue(id);
    try {
      await api("/end", { session_id: id });
      wipeConversation();
      show("before");
      tell("This check-in has ended.");
    } catch (e) {
      tell(
        "Local recording stopped. Ending the check-in was not confirmed; retry End check-in.",
        true,
      );
    }
  });
  async function submitTurn(text, supplied = null, requiredVersion = null, signal = null) {
    if (!S.id || !text || S.busy) return null;
    if (requiredVersion !== null && requiredVersion !== S.v) return null;
    stopSpeak();
    const stamp = S.epoch,
      id = S.id,
      version = S.v,
      generation = playback;
    S.lastReply = "";
    checkTTS();
    const channel = supplied || voiceDraft ? "voice" : "chat";
    const key = JSON.stringify([id, version, text]);
    if (S.attempt?.key !== key || supplied)
      S.attempt = {
        key,
        event_id:
          supplied ||
          crypto.randomUUID?.() ||
          "turn-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2),
      };
    S.busy = true;
    $("send").disabled = true;
    $("typing").textContent = "Waiting for a reply…";
    tell();
    let op = null;
    try {
      let allow =
        supplied === null &&
        !$("dialogue-option").hidden &&
        !$("dialogue-assist").disabled &&
        $("dialogue-assist").checked;
      let grant;
      if (allow) {
        op = { controller: new AbortController(), cancelled: false };
        pendingAssist = op;
        try {
          const cap = await api("/dialogue-capabilities", undefined, {
            signal: op.controller.signal,
          });
          if (
            !cap.enabled ||
            cap.provider !== dialogueProvider ||
            (dialogueProvider === "local-medgemma" && cap.state !== "verified")
          ) {
            allow = false;
          } else {
            grant = await api(
              "/dialogue-consent",
              { session_id: id, allowed: true, provider: dialogueProvider },
              { signal: op.controller.signal },
            );
            allow = Number.isInteger(grant.epoch);
          }
        } catch (e) {
          if (e.name === "AbortError" || op.cancelled) return null;
          allow = false;
        }
        if (op.cancelled || stamp !== S.epoch || id !== S.id) return null;
        if (!allow) {
          // A failed model grant must not swallow a manually submitted urgent
          // message. Same signed-in local service, no model and no provider switch.
          pendingAssist = null;
          op = null;
          $("dialogue-assist").checked = false;
          tell("Language help is unavailable. Checking your message here without a model.");
        }
      }
      const reply = await api(
        "/turn",
        {
          session_id: id,
          event_id: S.attempt.event_id,
          expected_version: version,
          text,
          channel,
          dialogue_assist: allow,
          ...(S.me?.live && (!S.me.workers_ai || S.aiGrant) ? { converse: true } : {}),
          ...(S.aiGrant ? { ai_grant: S.aiGrant } : {}),
          ...(allow ? { dialogue_epoch: grant.epoch } : {}),
        },
        op || signal ? { signal: op?.controller.signal || signal } : {},
      );
      if (stamp !== S.epoch || S.id !== id) return;
      const dec = reply.decision || {},
        receipt = reply.receipt || {};
      if (reply.reauth_required === true) {
        S.me = null;
        wipeConversation();
        S.savedText = "";
        $("access").value = "";
        show("entry");
        $("login-status").textContent =
          "For privacy, this session has ended. Sign in again." +
          (["urgent", "crisis"].includes(dec.act)
            ? " If someone is in immediate danger, contact local emergency services now."
            : "");
        return null;
      }
      if (!Number.isInteger(receipt.seq) || typeof dec.text !== "string")
        throw new Error("No readable reply was confirmed. Retry the unchanged message.");
      S.v = receipt.seq;
      S.attempt = null;
      showAlert();
      for (const old of $("log").querySelectorAll(".preview")) old.remove();
      bubble("You", text);
      bubble(
        "Disha",
        dec.text,
        dec,
        !reply.stop_audio && generation === playback && !S.isRecording && !S.micPending,
      );
      starters(dec);
      if (reply.ai_unavailable && !reply.closed)
        tell("AI is temporarily unavailable. Basic chat and approved topics still work.");
      if (S.me?.team && dec.release && !reply.closed) {
        const box = $("log").lastElementChild,
          panel = E("details");
        panel.append(
          E("summary", "Rate this answer"),
          E("small", "Only the selected rating and content version go to the review dashboard."),
        );
        for (const [reason, label] of [
          ["helpful", "Helpful"],
          ["unclear", "Unclear"],
          ["wrong_topic", "Wrong topic"],
          ["outdated", "Outdated"],
        ]) {
          const b = E("button", label, "quiet");
          b.type = "button";
          b.onclick = guard(b, async () => {
            await api("/feedback", { reason, session_id: id, event_id: receipt.event_id });
            panel.replaceChildren(E("summary", "Rating received"));
          });
          panel.append(b);
        }
        box.append(panel);
      }
      if (reply.closed) {
        $("call").hidden = true;
        abortMedia(true);
        resetDialogue();
        $("compose").hidden = true;
        $("suggestions").replaceChildren();
        $("external-tools").hidden = true;
        $("end").textContent = "Back to Today";
        $("end").focus();
        tell("This check-in has ended.");
      } else if (dec.proposal) proposalOption(text, dec, receipt);
      if ($("message").value.trim() === text) {
        $("message").value = "";
        voiceDraft = false;
      }
      return dec;
    } catch (err) {
      if (err.name !== "AbortError") {
        if (S.id === id && (!err.http || err.http >= 500))
          showAlert(
            "We couldn’t confirm your message. Retry it unchanged. If someone is in immediate danger, call local emergency services now.",
          );
        tell(errMsg(err), true);
      }
    } finally {
      if (op && pendingAssist === op) pendingAssist = null;
      if (stamp === S.epoch) {
        if (dialogueProvider !== "local-medgemma") $("dialogue-assist").checked = false;
        S.busy = false;
        $("send").disabled = false;
        $("typing").textContent = "";
      }
    }
  }
  const hf = window.DishaHandsFree({
    api,
    session: () => S.id,
    eligible: () => S.providerAvailable,
    version: () => S.v,
    draft: () => $("message").value,
    isPlaying: () => !!S.activeSpeech,
    interrupt: stopSpeak,
    prepare: () => abortMedia(),
    setEpoch: (e) => {
      S.providerEpoch = e;
      $("provider-consent").textContent =
        e === null ? "Allow Sarvam for this check-in" : "Revoke Sarvam permission";
      $("provider-send").disabled = true;
    },
    review: reviewText,
    commit: submitTurn,
    tell,
    error: errMsg,
  });
  const call = window.DishaCall({
    S,
    api,
    stopSpeak,
    voiceFor,
    prepare: () => abortMedia(),
    submit: submitTurn,
    review: reviewText,
    errMsg,
  });
  $("compose").onsubmit = async (e) => {
    e.preventDefault();
    if (hf.isActive()) await hf.stop("Hands-free stopped for typing.");
    const text = $("message").value.trim();
    if (call.active()) await call.send(text);
    else await submitTurn(text);
  };
  $("message").oninput = () => {
    call.edit();
    if (!$("message").value.trim()) voiceDraft = false;
    stopSpeak();
    if (hf.isActive()) hf.stop("Hands-free stopped. Continue by typing.");
  };
  $("message").onkeydown = (e) => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      $("compose").requestSubmit();
    }
  };
  async function speechMode() {
    $("sarvam-option").disabled = $("sarvam-option").hidden = !S.me?.codemix;
    if ($("call-lang").value === "codemix") $("call-lang").value = "hi";
    $("call-lang").dispatchEvent(new Event("change"));
    const stamp = S.epoch;
    S.source = "none";
    $("mic").disabled = true;
    $("voice-status").textContent = "Checking speech availability…";
    if (S.me?.live) {
      $("voice-status").textContent =
        "Use Start voice call above. Check the transcript before sending.";
      $("mic").hidden = true;
      return;
    }
    try {
      const s = await api("/speech/status");
      if (stamp !== S.epoch) return;
      if (s.available === true && navigator.mediaDevices?.getUserMedia && window.AudioContext) {
        S.source = "server";
        $("mic").textContent = "Record a message";
        $("voice-status").textContent =
          "Record up to 11 seconds in English. Preview the clip before sending it to this app for transcription.";
      }
    } catch {
      /* Type remains available on provider or setup failure. */
    }
    if (stamp !== S.epoch) return;
    if (stamp !== S.epoch) return;
    if (S.source === "none")
      $("voice-status").textContent =
        "Voice input isn’t available in this browser or installation. Type your message below.";
    $("mic").disabled = S.source === "none";
  }
  function reviewText(t, warning = "") {
    if (warning) {
      stopSpeak();
      S.lastReply = "";
      checkTTS();
      showAlert(warning);
      $("suggestions").replaceChildren();
    }
    if (typeof t !== "string" || !t.trim()) {
      tell("No words were recognized. Try again or type instead.", true);
      return;
    }
    const next = ($("message").value.trim() + " " + t.trim()).trim();
    if (next.length > 1800) {
      tell("The draft is too long. Shorten it before adding more speech.", true);
      return;
    }
    voiceDraft = true;
    $("message").value = next;
    $("message").focus();
    tell("Review the words, edit anything misheard, then choose Send message.");
  }
  function finishRecording() {
    if (!S.isRecording && !S.micPending) return;
    S.micPending = S.isRecording = false;
    const c = S.rec.stop(true);
    $("stop").hidden = true;
    $("mic").hidden = false;
    $("mic").disabled = S.source === "none";
    if (!c || c.seconds < 0.25) {
      tell("That recording was too short. Try again or type instead.");
      return;
    }
    clearClip();
    S.clip = c.blob;
    S.clipSeconds = c.seconds;
    $("provider-send").disabled = !(S.providerEpoch !== null && c.seconds <= 8);
    S.clipUrl = URL.createObjectURL(c.blob);
    $("clip").src = S.clipUrl;
    $("transcribe").hidden = S.source === "external";
    $("clip-label").textContent =
      "Your recording · " + c.seconds.toFixed(1) + " seconds · not sent";
    $("record-panel").hidden = false;
    tell();
  }
  $("stop").onclick = finishRecording;
  $("mic").onclick = async () => {
    if (!S.id || S.micPending || S.isRecording || S.source === "none") return;
    abortMedia();
    const epoch = S.mediaEpoch,
      id = S.id;
    S.micPending = true;
    $("mic").disabled = true;
    $("mic").hidden = true;
    $("stop").hidden = false;
    tell("Microphone requested. Stop at any time.");
    try {
      await S.rec.start(finishRecording);
      if (S.mediaEpoch !== epoch || S.id !== id) return;
      S.isRecording = true;
      S.micPending = false;
      tell("Recording. Stop when you finish speaking.");
    } catch (e) {
      if (S.mediaEpoch === epoch) {
        abortMedia();
        if (e.name !== "AbortError") tell(errMsg(e), true);
      }
    }
  };
  async function providerMode() {
    if (S.me?.synthetic === false) return;
    const epoch = S.epoch;
    try {
      const d = await api("/provider/status");
      if (epoch !== S.epoch || !S.id) return;
      S.providerAvailable =
        d.available === true && !!navigator.mediaDevices?.getUserMedia && !!window.AudioContext;
      $("external-tools").hidden = !S.providerAvailable;
    } catch {
      /* provider integration is optional; never assume it exists */
    }
  }
  $("provider-consent").onclick = guard($("provider-consent"), async () => {
    if (!S.id || !S.providerAvailable) return;
    if (hf.isActive()) {
      await hf.stop("Hands-free and provider permission stopped.");
      return;
    }
    const allow = S.providerEpoch === null;
    if (
      allow &&
      !window.confirm(
        "Allow sharing fictional voice with Sarvam for this check-in? Each clip will still require the separate send button.",
      )
    )
      return;
    if (!allow) {
      S.speechController?.abort();
      $("provider-send").disabled = true;
    }
    const d = await api("/provider/consent", { session_id: S.id, allowed: allow });
    S.providerEpoch = allow && d.allowed === true && Number.isInteger(d.epoch) ? d.epoch : null;
    $("provider-consent").textContent =
      S.providerEpoch === null ? "Allow Sarvam for this check-in" : "Revoke Sarvam permission";
    $("provider-info").textContent =
      S.providerEpoch === null
        ? "External transcription is off."
        : "External permission is on. Preview a clip of eight seconds or less before sending.";
    $("provider-send").disabled = !(S.clip && S.clipSeconds <= 8 && S.providerEpoch !== null);
    if (S.source === "none" && S.providerEpoch !== null) {
      S.source = "external";
      $("mic").disabled = false;
      $("mic").textContent = "Record a message";
      $("voice-status").textContent =
        "Record and preview an English fictional clip. External transcription requires your separate Send to Sarvam action.";
    }
    if (S.source === "external" && S.providerEpoch === null) {
      abortMedia();
      S.source = "none";
      $("mic").disabled = true;
      $("voice-status").textContent = "External transcription is off. Type to continue.";
    }
  });
  $("provider-send").onclick = guard($("provider-send"), async () => {
    if (!S.id || S.providerEpoch === null || !S.clip || S.clipSeconds > 8)
      throw new Error("Record and preview a clip of eight seconds or less first.");
    const epoch = S.mediaEpoch;
    S.speechController?.abort();
    const ctrl = new AbortController();
    S.speechController = ctrl;
    try {
      const d = await api("/provider/transcribe", S.clip, {
        signal: ctrl.signal,
        headers: { "X-Disha-Encounter": S.id, "X-Disha-Voice-Epoch": String(S.providerEpoch) },
      });
      if (epoch !== S.mediaEpoch) return;
      clearClip();
      reviewText(d.text, d.warning);
    } finally {
      if (epoch === S.mediaEpoch) S.speechController = null;
      setTimeout(() => {
        $("provider-send").disabled = !(S.clip && S.clipSeconds <= 8 && S.providerEpoch !== null);
      }, 0);
    }
  });
  $("discard").onclick = () => {
    abortMedia();
    tell("Recording discarded.");
  };
  $("transcribe").onclick = guard($("transcribe"), async () => {
    if (!S.clip || !S.id) return;
    const epoch = S.mediaEpoch,
      ctrl = new AbortController();
    S.speechController = ctrl;
    tell("Transcribing your English clip. You’ll review it before sending.");
    try {
      const r = await api("/speech", S.clip, { signal: ctrl.signal });
      if (epoch !== S.mediaEpoch) return;
      clearClip();
      reviewText(r.text || r.transcript, r.warning);
    } finally {
      if (epoch === S.mediaEpoch) S.speechController = null;
    }
  });
  // Do not leave a live mic or private in-memory transcript behind on navigation.
  window.addEventListener("pagehide", () => {
    wipeConversation();
    S.me = null;
    show("entry");
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      if (hf.isActive()) hf.stop("Hands-free stopped when the page was hidden.");
      if (S.isRecording || S.micPending || S.recognizer || S.speechController) abortMedia();
      stopSpeak();
    }
  });
  async function restore() {
    try {
      S.me = await api("/me");
      if (S.me?.subject_id) show("before");
      else show("entry");
    } catch {
      S.me = null;
      show("entry");
    }
  }
  async function configure() {
    try {
      const started = Date.now();
      let r;
      // Only repeat a read-only startup check. Never replay a sign-in or voice upload.
      for (const wait of [0, 2000, 5000, 10000, 15000, 15000, 15000, 10000]) {
        if (wait) await new Promise((resolve) => setTimeout(resolve, wait));
        if (Date.now() - started > 85000) break;
        r = await fetch("/health/live", { cache: "no-store" });
        if (![502, 503, 504].includes(r.status)) break;
      }
      if (!r?.ok) throw new Error();
      const config = await r.json();
      if (!["personal", "synthetic"].includes(config.mode)) throw new Error();
      $("code-fields").hidden = !!config.team;
      if (config.mode === "personal") {
        document.querySelector(".scope").textContent =
          "Private journal on this computer. Records are stored in local SQLite without app-level encryption. Keep sensitive medical details out. Disha cannot diagnose or dispatch help.";
        document.querySelector("#before .scope").textContent =
          "Personal journal. Disha cannot diagnose, contact a medical team or dispatch help.";
        $("allow-review").closest("details").hidden = true;
        $("consent").nextSibling.textContent = " I agree to start this local check-in.";
        $("memory").nextSibling.textContent =
          " Save my preferences, dinner copies and journal on this computer.";
        $("profile-fold").querySelector(".hint").textContent =
          "Enable memory to use your notes across chats and reviewed voice messages. You can clear them here.";
        $("entry-note").placeholder = "What would you like to remember?";
        document.querySelector(".welcome .eyebrow").textContent = "Personal workspace";
        if (config.cloud) {
          document.querySelector(".scope").textContent =
            "Private cloud pilot for one owner. Use fictional details only. Disha cannot diagnose or dispatch help.";
          document.querySelector("#before .scope").textContent =
            "Cloud pilot · For testing only. Disha cannot diagnose, contact a clinician or dispatch help.";
          $("memory").nextSibling.textContent =
            " Save my confirmed preferences, dinner copies and notes on the server.";
          if (config.team) {
            $("code-fields").hidden = true;
            $("access").disabled = true;
            $("passkeys").hidden = false;
            document.querySelector(".welcome .eyebrow").textContent = "Patient sign-in";
            document.querySelector(".scope").textContent =
              "Invitation-only evaluation. Use fictional data. Disha can explain reviewed topics but cannot diagnose, prescribe or send help.";
          }
        }
        if (config.assistant) {
          $("consent").nextSibling.textContent = config.workers_ai
            ? " I agree to start this check-in with fictional information."
            : " I agree to use this AI conversation service for this visit.";
          document.querySelector(".story h1").textContent = "Let’s talk.";
          document.querySelector(".lead").textContent =
            "Chat or speak with Disha in English, Hindi or a mix of both. Pick up where you left off with the details you choose to save.";
        }
      }
      return true;
    } catch {
      $("login-status").textContent = "Disha couldn’t start. Wait a minute and reload this page.";
      return false;
    }
  }
  async function openWorkspace() {
    $("code-fields").hidden = true;
    $("login-status").textContent = "Starting Disha…";
    const delay = setTimeout(() => {
      $("login-status").textContent =
        "Starting Disha… After a break, the free server can take about a minute to wake up.";
    }, 3500);
    try {
      if (!(await configure())) return;
    } finally {
      clearTimeout(delay);
      if ($("login-status").textContent.startsWith("Starting Disha"))
        $("login-status").textContent = "";
    }
    await restore();
  }
  openWorkspace();
})();
