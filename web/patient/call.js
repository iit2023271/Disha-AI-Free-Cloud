/* Single-flight turn-taking. Stop cancels capture, transcription and playback.
   A submitted turn can finish on the server, but cannot restart a stopped call. */
"use strict";
window.DishaCall = ({ api, S, submit, review, stopSpeak, voiceFor, prepare, errMsg }) => {
  const $ = (id) => document.getElementById(id),
    recorder = new window.DishaRecorder();
  let run = null,
    phase = "off",
    timer = null,
    utterance = null;
  const languageControl = $("call-lang");
  function syncReview() {
    const mustReview = !!S.me?.team || languageControl.value !== "en";
    if (mustReview) $("call-auto").checked = false;
    $("call-auto").disabled = !!run || mustReview;
    $("call-auto").closest("label").hidden = mustReview;
  }
  languageControl.onchange = syncReview;
  function status(next, message) {
    phase = next;
    $("call").dataset.phase = next;
    $("call-title").textContent = run ? "Voice call" : "Talk to Disha";
    $("call-state").textContent = message;
    $("call-start").hidden = !!run;
    $("call-end").hidden = !run;
    languageControl.disabled = !!run;
    syncReview();
    $("call-next").hidden = !["listen", "speak", "review", "pause"].includes(next);
    $("call-next").textContent =
      next === "listen"
        ? "Finish speaking"
        : next === "speak"
          ? "Interrupt"
          : next === "review"
            ? "Discard & retry"
            : "Resume";
    for (const id of ["mic", "read", "replay", "silence"]) if ($(id)) $(id).inert = !!run;
  }
  function active(r) {
    return run === r && !!r && !document.hidden && r.id === S.id && !r.abort.signal.aborted;
  }
  function silence() {
    clearTimeout(timer);
    if (utterance) {
      utterance.onend = utterance.onerror = null;
      utterance = null;
      window.speechSynthesis?.cancel();
    }
  }
  function stop(message = "Call ended. You can keep chatting.") {
    if (!run) return;
    const r = run;
    run = null;
    r.abort.abort();
    recorder.stop(false);
    silence();
    status("off", message);
  }
  function play(r, text) {
    if (!active(r)) return;
    const v = voiceFor(text);
    if (!v) {
      status("pause", "Reply shown below. No compatible device voice. Resume to speak again.");
      return;
    }
    status("speak", "Disha is speaking. Your microphone is off.");
    const u = new SpeechSynthesisUtterance(text);
    utterance = u;
    u.voice = v;
    u.lang = v.lang;
    u.onend = () => {
      if (!active(r) || utterance !== u) return;
      clearTimeout(timer);
      utterance = null;
      listen(r);
    };
    u.onerror = () => {
      if (!active(r) || utterance !== u) return;
      silence();
      status("pause", "Playback stopped. Read the reply or resume.");
    };
    timer = setTimeout(() => {
      if (active(r) && utterance === u) {
        silence();
        status("pause", "Playback paused. You can resume.");
      }
    }, 30000);
    try {
      speechSynthesis.speak(u);
    } catch {
      u.onerror();
    }
  }
  function received(r, decision) {
    if (!active(r)) return;
    if (!decision) {
      stop("No confirmed reply. Check your connection and retry the message.");
      return;
    }
    if (
      decision.proposal ||
      decision.self_report ||
      decision.confirm_lookup ||
      [
        "unknown",
        "privacy_stop",
        "risk_check",
        "possible_urgent",
        "clarify_urgent",
        "urgent",
        "crisis",
        "human_review",
        "already_processed",
      ].includes(decision.act)
    ) {
      stop("Call paused for review. Read the response below before continuing.");
      if (["urgent", "crisis", "risk_check", "clarify_urgent"].includes(decision.act))
        $("log").lastElementChild?.scrollIntoView({ block: "nearest" });
      return;
    }
    play(r, decision.text);
  }
  async function listen(r) {
    if (!active(r)) return;
    if (S.busy || $("message").value.trim()) {
      stop("Finish your draft before speaking.");
      return;
    }
    status("opening", "Opening your microphone…");
    const version = S.v;
    try {
      await recorder.start((info) => capture(r, version, info), {
        seconds: r.language === "codemix" ? 8 : 11,
        detectSilence: true,
        keepOpening: true,
      });
      if (active(r) && phase === "opening")
        status(
          "listen",
          "Listening… Pause briefly, then speak for up to " +
            (r.language === "codemix" ? 8 : 11) +
            " seconds.",
        );
    } catch (e) {
      if (active(r)) stop(errMsg(e));
    }
  }
  async function capture(r, version, info) {
    if (!active(r) || !["listen", "opening"].includes(phase)) return;
    const clip = recorder.stop(true);
    if (!clip || clip.seconds < 0.25 || !info.heard) {
      stop("No clear speech detected. Try again or type.");
      return;
    }
    const external = r.language === "codemix";
    if (
      external &&
      !window.confirm(
        "Send only this recording to Sarvam AI for Hindi and English transcription? It may contain sensitive details. Cancel to discard the clip.",
      )
    ) {
      stop("Clip discarded. No audio sent.");
      return;
    }
    if (!active(r)) return;
    status(
      "transcribe",
      external ? "Transcribing with Sarvam… Microphone off." : "Transcribing… Microphone off.",
    );
    try {
      const result = await api("/live/speech", clip.blob, {
        signal: r.abort.signal,
        headers: {
          "X-Disha-Session": r.id,
          "X-Disha-Version": String(version),
          "X-Disha-Language": r.language,
          ...(S.me?.workers_ai && S.aiGrant ? { "X-Disha-Clip-Consent": "cf-" + S.aiGrant } : {}),
          ...(external ? { "X-Disha-Clip-Consent": "sarvam-one-clip" } : {}),
        },
      });
      if (!active(r)) return;
      if (version !== S.v || S.busy || $("message").value.trim()) {
        stop("Conversation changed. Recording discarded.");
        return;
      }
      if (
        result.warning ||
        result.requires_confirmation ||
        clip.openingSpeech ||
        !r.auto ||
        info.reason === "limit"
      ) {
        if (result.warning) stop("Call stopped. Check the urgent message below.");
        else
          status(
            "review",
            clip.openingSpeech
              ? "Check the opening words and edit anything missed. Send to continue."
              : "Check the transcript below. Edit it and send to continue.",
          );
        review(result.text, result.warning);
        return;
      }
      status("think", "Waiting for Disha… Microphone off.");
      received(r, await submit(result.text, "live-" + crypto.randomUUID(), version));
    } catch (e) {
      if (active(r)) stop(errMsg(e));
    }
  }
  $("call-start").onclick = () => {
    if (run || !S.id || !S.me?.live || S.busy || document.hidden) return;
    if ($("message").value.trim() || S.clip || S.isRecording || S.micPending) {
      status("off", "Send or discard your draft before starting a call.");
      return;
    }
    prepare();
    stopSpeak();
    $("read").checked = false;
    if (!navigator.mediaDevices?.getUserMedia || !window.AudioContext) {
      status("off", "This browser cannot use the microphone. Continue by typing.");
      return;
    }
    run = {
      abort: new AbortController(),
      id: S.id,
      language: $("call-lang").value,
      auto: !S.me.team && languageControl.value === "en" && $("call-auto").checked,
    };
    listen(run);
  };
  $("call-end").onclick = () => stop();
  $("call-next").onclick = () => {
    const r = run;
    if (!active(r)) return;
    if (phase === "listen") {
      capture(r, S.v, { heard: true, reason: "manual" });
      return;
    }
    if (phase === "review") {
      $("message").value = "";
      $("message").dispatchEvent(new Event("input"));
    }
    if (["pause", "review", "speak"].includes(phase)) {
      silence();
      listen(r);
    }
  };
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) stop("Call ended when the page was hidden.");
  });
  window.addEventListener("pagehide", () => stop());
  return {
    stop,
    active: () => !!run,
    edit() {
      if (run && phase !== "review") stop("Call ended for typing.");
    },
    async send(text) {
      const r = run;
      if (!r || phase !== "review" || !text || S.busy) return;
      status("think", "Waiting for Disha… Microphone off.");
      received(r, await submit(text));
    },
  };
};
