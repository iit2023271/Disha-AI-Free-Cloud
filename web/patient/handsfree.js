/* Optional phrase-limited loop. Off unless explicitly enabled per encounter.
   No wake word, no ambient monitoring and no network retry. A stopped request
   may already have reached the server; cancellation never asserts otherwise. */
(() => {
  "use strict";
  window.DishaHandsFree = ({
    api,
    session,
    eligible,
    version,
    draft,
    isPlaying,
    interrupt,
    prepare,
    setEpoch,
    review,
    commit,
    tell,
    error,
  }) => {
    const start = document.getElementById("hf-start"),
      stop = document.getElementById("hf-stop"),
      line = document.getElementById("hf-state");
    let active = false,
      gen = 0,
      id = null,
      epoch = null,
      abort = null,
      timer = null,
      turns = 0,
      deadline = 0,
      grant = null,
      revoking = false,
      rec = new window.DishaRecorder();
    const wait = (ms) => new Promise((r) => setTimeout(r, ms));
    const same = (g) => active && g === gen && !!id && session() === id && !document.hidden;
    const localSafe = (s) =>
      /^(?:who are you|what is your name|are you an ai|are you a real person|please (?:speak|talk) (?:more )?slowly|(?:speak|talk) (?:more )?slowly|please repeat(?: that)?|can you repeat that|can you speak more slowly)[.!?]?$/i.test(
        s.trim(),
      );
    async function halt(msg = "", revoke = true) {
      const prev = id,
        was = active,
        pending = grant;
      gen++;
      active = false;
      id = null;
      epoch = null;
      if (abort) abort.abort();
      abort = null;
      clearTimeout(timer);
      rec.stop(false);
      stop.hidden = true;
      start.hidden = false;
      start.disabled = was;
      if (was) interrupt();
      if (msg) line.textContent = msg;
      if (was) {
        revoking = true;
        setEpoch(null);
        if (revoke && prev) {
          try {
            if (pending) await pending.catch(() => {});
            await api("/provider/consent", {
              session_id: prev,
              allowed: false,
              hands_free_low_risk: false,
            });
          } catch {
            if (session() === prev)
              line.textContent += " Local capture is stopped; server revocation was not confirmed.";
          }
        }
        revoking = false;
        start.disabled = false;
      }
    }
    async function listen(g) {
      if (!same(g)) return;
      if (turns >= 6 || Date.now() > deadline) {
        await halt("Hands-free time limit reached. Microphone stopped.");
        return;
      }
      if (draft().trim()) {
        await halt("Existing draft preserved. Review it before restarting.");
        return;
      }
      const t = Date.now();
      while (isPlaying() && same(g) && Date.now() - t < 15000) await wait(100);
      if (!same(g)) return;
      if (isPlaying()) {
        await halt("Playback did not finish. Microphone stayed off.");
        return;
      }
      line.textContent = "Listening for one short phrase…";
      let ended = false;
      try {
        await rec.start(
          async ({ heard, reason }) => {
            if (ended || !same(g)) return;
            ended = true;
            const clip = rec.stop(true);
            if (!heard || !clip || clip.seconds < 0.25 || clip.seconds > 8) {
              await halt("No clear phrase was detected. Nothing was sent.");
              return;
            }
            line.textContent = "Microphone stopped. Transcribing this phrase…";
            const ctrl = new AbortController();
            abort = ctrl;
            timer = setTimeout(() => ctrl.abort(), 15000);
            try {
              const d = await api("/provider/transcribe", clip.blob, {
                signal: ctrl.signal,
                headers: { "X-Disha-Encounter": id, "X-Disha-Voice-Epoch": String(epoch) },
              });
              clearTimeout(timer);
              if (!same(g)) return;
              const text = typeof d.text === "string" ? d.text.trim() : "";
              // If the clip ended by hitting a limit, the phrase may have been cut off.
              if (
                reason !== "silence" ||
                d.auto_eligible !== true ||
                !localSafe(text) ||
                typeof d.event_id !== "string" ||
                !Number.isInteger(d.expected_version) ||
                d.expected_version !== version() ||
                draft().trim()
              ) {
                if (text && same(g)) review(text, d.warning);
                await halt(
                  "Hands-free paused. Check the draft and send it yourself if it’s right.",
                );
                return;
              }
              line.textContent = "Sending a confirmed low-risk phrase…";
              const r = await commit(text, d.event_id, d.expected_version, ctrl.signal);
              if (!same(g)) return;
              if (!r) {
                await halt("Delivery was not confirmed. Check the conversation before retrying.");
                return;
              }
              turns++;
              if (!["identity", "repeat", "slow", "clarify", "listen", "pace"].includes(r.act)) {
                await halt("Hands-free paused after this reply. Read it before continuing.");
                return;
              }
              line.textContent = "Reply received. Microphone is off during read-aloud.";
              await wait(300);
              if (same(g)) await listen(g);
            } catch (e) {
              if (!same(g)) return;
              await halt("Hands-free paused. No retry was sent.");
              if (e.name !== "AbortError") tell(error(e), true);
            } finally {
              clearTimeout(timer);
              if (abort === ctrl) abort = null;
            }
          },
          { seconds: 7, detectSilence: true },
        );
      } catch (e) {
        if (!same(g)) return;
        await halt("Microphone stopped.");
        if (e.name !== "AbortError") tell(error(e), true);
      }
    }
    start.onclick = async () => {
      if (active || revoking || !session() || !eligible()) return;
      if (draft().trim()) {
        tell("Send or clear the current draft first.");
        return;
      }
      const ok = window.confirm(
        "Start hands-free? Short fictional voice clips will go to Sarvam after each pause. Simple navigation phrases may be sent to Disha automatically. Stop anytime.",
      );
      if (!ok) return;
      prepare();
      active = true;
      const g = ++gen;
      id = session();
      turns = 0;
      deadline = Date.now() + 90000;
      start.hidden = true;
      stop.hidden = false;
      line.textContent = "Requesting hands-free permission…";
      try {
        grant = api("/provider/consent", {
          session_id: id,
          allowed: true,
          hands_free_low_risk: true,
        });
        const d = await grant;
        grant = null;
        if (!same(g)) return;
        if (d.allowed !== true || !Number.isInteger(d.epoch) || d.hands_free_low_risk !== true) {
          await halt("Hands-free wasn’t confirmed by the server. No clips were recorded.");
          return;
        }
        epoch = d.epoch;
        setEpoch(epoch);
        await listen(g);
      } catch (e) {
        if (same(g)) {
          await halt("Hands-free unavailable. Nothing else will be recorded.");
          if (e.name !== "AbortError") tell(error(e), true);
        }
      }
    };
    stop.onclick = () =>
      halt(
        "Microphone stopped; no more clips will be sent. Any already-submitted turn may have been recorded.",
      );
    return { isActive: () => active, stop: halt };
  };
})();
