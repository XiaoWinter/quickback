(function () {
  const root = document.getElementById("listen-root");
  let api = null;
  let report = null;
  let onDone = null;
  let page = null;
  let heard = new Set();
  let revealed = new Set();
  let busyKey = "";
  let recording = null;
  let stream = null;
  let recorder = null;
  let chunks = [];
  let startedAt = 0;
  let mimeType = "";
  let uploading = false;
  let durationBySrc = {};
  let savingCut = "";
  let cutTimers = {};
  const STEP_MS = 200;
  const CUT_SAVE_MS = 280;

  function line(className, text) {
    const p = document.createElement("p");
    p.className = className;
    p.textContent = text;
    return p;
  }

  function provider() {
    const select = document.getElementById("provider");
    return (select && select.value) || "gemini";
  }

  function packText(pack) {
    if (typeof pack === "string") return pack;
    return String((pack && pack.en) || "");
  }

  function sliceRatios(full, piece) {
    if (window.QuickbackSlice && window.QuickbackSlice.ratios) {
      return window.QuickbackSlice.ratios(full, piece);
    }
    const needle = (piece || "").trim();
    const at = full.toLowerCase().indexOf(needle.toLowerCase());
    if (!needle || at < 0 || !full.length) return null;
    return { start: at / full.length, end: (at + needle.length) / full.length };
  }

  function packKey(passageIndex, packIndex) {
    return `${passageIndex}:${packIndex}`;
  }

  function clockMs(ms) {
    const total = Math.max(0, Number(ms) || 0) / 1000;
    const whole = Math.floor(total);
    const tenths = Math.round((total - whole) * 10);
    const minutes = Math.floor(whole / 60);
    const seconds = whole % 60;
    return `${minutes}:${String(seconds).padStart(2, "0")}.${tenths}`;
  }

  function autoRange(passage, text, durationSec) {
    const ratios = sliceRatios(passage.en || "", text);
    if (!ratios || !durationSec || durationSec <= 0) return null;
    const start = Math.max(0, durationSec * ratios.start - 0.05);
    const end = Math.min(durationSec, Math.max(start + 0.28, durationSec * ratios.end + 0.08));
    return { start, end };
  }

  function packHasManualCut(pack) {
    return pack && (pack.start_ms != null || pack.end_ms != null);
  }

  function effectiveRangeMs(pack, passage, text, durationSec) {
    const auto = autoRange(passage, text, durationSec);
    if (!auto) return null;
    const maxMs = Math.round(durationSec * 1000);
    let startMs =
      pack && pack.start_ms != null && Number.isFinite(Number(pack.start_ms))
        ? Math.round(Number(pack.start_ms))
        : Math.round(auto.start * 1000);
    let endMs =
      pack && pack.end_ms != null && Number.isFinite(Number(pack.end_ms))
        ? Math.round(Number(pack.end_ms))
        : Math.round(auto.end * 1000);
    startMs = Math.max(0, Math.min(maxMs, startMs));
    endMs = Math.max(startMs + 280, Math.min(maxMs, endMs));
    return { startMs, endMs };
  }

  function playWindow(pack, passage, text, durationSec) {
    const range = effectiveRangeMs(pack, passage, text, durationSec);
    if (!range) return null;
    return { start: range.startMs / 1000, end: range.endMs / 1000 };
  }

  function allHeard() {
    if (!page) return false;
    let total = 0;
    (page.passages || []).forEach((passage) => {
      total += (passage.packs || []).length;
    });
    return total > 0 && heard.size >= total;
  }

  function recordingBlock() {
    const local = location.hostname === "127.0.0.1" || location.hostname === "localhost";
    if (!window.isSecureContext || !navigator.mediaDevices) {
      return local
        ? "这个浏览器不能录音。请用 Chrome 或 Edge 打开。"
        : "这个地址不能录音。请改用本机 https 地址打开。";
    }
    if (!window.MediaRecorder) return "这个浏览器不能录音。请用 Chrome 或 Edge 打开。";
    return "";
  }

  function stopStream() {
    if (stream) stream.getTracks().forEach((track) => track.stop());
    stream = null;
  }

  function compatibleSrc(src) {
    if (window.QuickbackPlayer && window.QuickbackPlayer.compatibleSrc) {
      return window.QuickbackPlayer.compatibleSrc(src);
    }
    return src;
  }

  function retellSrc(questionId, pi, qi, version) {
    const stamp = encodeURIComponent(version || "1");
    return compatibleSrc(`/api/tasks/listen/${encodeURIComponent(questionId)}/retell/${pi}/${qi}?v=${stamp}`);
  }

  async function ensureAudio(passage) {
    const audio = passage.audio || {};
    if (audio.has_speech && audio.audio_url) return audio.audio_url;
    if (!audio.create_url) throw new Error("这段还没有发音入口。");
    await api(audio.create_url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ provider: provider() }),
    });
    audio.has_speech = true;
    return audio.audio_url;
  }

  async function audioDuration(src) {
    if (!src) return 0;
    if (durationBySrc[src] > 0) return durationBySrc[src];
    if (!window.QuickbackSlice || !window.QuickbackSlice.duration) return 0;
    const seconds = await window.QuickbackSlice.duration(src);
    if (seconds > 0) durationBySrc[src] = seconds;
    return seconds || 0;
  }

  async function preparePassage(passage) {
    const src = await ensureAudio(passage);
    const seconds = await audioDuration(src);
    passage._duration = seconds;
    passage._src = src;
    return { src, seconds };
  }

  async function playPack(button, passage, passageIndex, packIndex, pack) {
    const text = packText(pack);
    const key = packKey(passageIndex, packIndex);
    if (busyKey === key || recording || uploading) return;
    busyKey = key;
    button.disabled = true;
    button.textContent = "准备中…";
    try {
      const { src, seconds } = await preparePassage(passage);
      const span = playWindow(pack, passage, text, seconds);
      if (!span) throw new Error("切不出这一段的发音位置。");
      button.disabled = false;
      button.textContent = "再听";
      if (window.QuickbackSlice) {
        window.QuickbackSlice.playRange(button, src, span.start, span.end);
      }
      heard.add(key);
      button.classList.add("is-heard");
      renderTiming(button.closest(".listen-pack"), passageIndex, packIndex, pack, passage);
      renderFooter();
      if (report) report("");
    } catch (error) {
      button.disabled = false;
      button.textContent = heard.has(key) ? "再听" : "听这段";
      if (report) report(error.message);
    } finally {
      busyKey = "";
    }
  }

  function paintTimingValues(row, pack, passage) {
    if (!row) return;
    const text = packText(pack);
    const range = effectiveRangeMs(pack, passage, text, passage._duration || 0);
    const startEl = row.querySelector("[data-cut-value='start_ms']");
    const endEl = row.querySelector("[data-cut-value='end_ms']");
    if (startEl) {
      startEl.textContent = range ? clockMs(range.startMs) : "—:—.-";
      startEl.classList.toggle("is-manual", pack.start_ms != null);
    }
    if (endEl) {
      endEl.textContent = range ? clockMs(range.endMs) : "—:—.-";
      endEl.classList.toggle("is-manual", pack.end_ms != null);
    }
    const reset = row.querySelector("[data-cut-reset]");
    if (reset) reset.hidden = !packHasManualCut(pack);
  }

  function queueCutSave(pi, qi) {
    const key = packKey(pi, qi);
    if (cutTimers[key]) clearTimeout(cutTimers[key]);
    cutTimers[key] = setTimeout(() => {
      delete cutTimers[key];
      flushCutSave(pi, qi);
    }, CUT_SAVE_MS);
  }

  async function flushCutSave(pi, qi, clear) {
    if (!page || !page.question) return;
    const passage = (page.passages || [])[pi];
    const pack = passage && (passage.packs || [])[qi];
    if (!passage || !pack) return;
    const key = packKey(pi, qi);
    if (cutTimers[key]) {
      clearTimeout(cutTimers[key]);
      delete cutTimers[key];
    }
    savingCut = key;
    try {
      const body = clear
        ? { clear: true }
        : { start_ms: pack.start_ms, end_ms: pack.end_ms };
      const saved = await api(
        `/api/tasks/listen/${encodeURIComponent(page.question.id)}/cut/${pi}/${qi}`,
        {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
      );
      pack.start_ms = saved.start_ms;
      pack.end_ms = saved.end_ms;
      const row = root && root.querySelector(`[data-pack-key="${key}"]`);
      paintTimingValues(row, pack, passage);
      if (report) report("");
    } catch (error) {
      if (report) report(error.message);
    } finally {
      if (savingCut === key) savingCut = "";
    }
  }

  async function nudgeCut(pi, qi, field, deltaMs) {
    if (!page || !page.question || recording || uploading) return;
    const passage = (page.passages || [])[pi];
    const pack = passage && (passage.packs || [])[qi];
    if (!passage || !pack) return;
    try {
      if (!(passage._duration > 0)) await preparePassage(passage);
      const seconds = passage._duration || 0;
      const range = effectiveRangeMs(pack, passage, packText(pack), seconds);
      if (!range) throw new Error("还读不到这段录音时长。");
      const maxMs = Math.round(seconds * 1000);
      let startMs = range.startMs;
      let endMs = range.endMs;
      if (field === "end_ms") {
        endMs = Math.max(startMs + 280, Math.min(maxMs, endMs + deltaMs));
      } else {
        startMs = Math.max(0, Math.min(endMs - 280, startMs + deltaMs));
      }
      pack.start_ms = startMs;
      pack.end_ms = endMs;
      const row = root && root.querySelector(`[data-pack-key="${packKey(pi, qi)}"]`);
      paintTimingValues(row, pack, passage);
      queueCutSave(pi, qi);
      if (report) report("");
    } catch (error) {
      if (report) report(error.message);
    }
  }

  function timeField(box, { labelText, field, valueMs, manual, locked, pi, qi }) {
    const wrap = document.createElement("div");
    wrap.className = "listen-timing-field";

    const label = document.createElement("span");
    label.className = "listen-timing-label";
    label.textContent = labelText;

    const minus = document.createElement("button");
    minus.type = "button";
    minus.className = "text-btn listen-cut-btn";
    minus.textContent = "−";
    minus.title = "−0.2 秒";
    minus.disabled = locked;
    minus.addEventListener("click", () => nudgeCut(pi, qi, field, -STEP_MS));

    const value = document.createElement("span");
    value.className = "listen-timing-value" + (manual ? " is-manual" : "");
    value.dataset.cutValue = field;
    value.textContent = valueMs == null ? "—:—.-" : clockMs(valueMs);

    const plus = document.createElement("button");
    plus.type = "button";
    plus.className = "text-btn listen-cut-btn";
    plus.textContent = "+";
    plus.title = "+0.2 秒";
    plus.disabled = locked;
    plus.addEventListener("click", () => nudgeCut(pi, qi, field, STEP_MS));

    wrap.append(label, minus, value, plus);
    box.appendChild(wrap);
  }

  function renderTiming(row, pi, qi, pack, passage) {
    if (!row) return;
    let box = row.querySelector("[data-listen-timing]");
    if (!box) {
      box = document.createElement("div");
      box.dataset.listenTiming = "1";
      box.className = "listen-timing";
      const body = row.querySelector("[data-listen-body]");
      if (body) row.insertBefore(box, body.nextSibling);
      else row.appendChild(box);
    }

    box.replaceChildren();
    const text = packText(pack);
    const seconds = passage._duration || 0;
    const range = effectiveRangeMs(pack, passage, text, seconds);
    const locked = Boolean(recording) || uploading;

    timeField(box, {
      labelText: "起始",
      field: "start_ms",
      valueMs: range ? range.startMs : null,
      manual: pack.start_ms != null,
      locked,
      pi,
      qi,
    });
    timeField(box, {
      labelText: "结束",
      field: "end_ms",
      valueMs: range ? range.endMs : null,
      manual: pack.end_ms != null,
      locked,
      pi,
      qi,
    });

    const reset = document.createElement("button");
    reset.type = "button";
    reset.className = "text-btn listen-timing-reset";
    reset.dataset.cutReset = "1";
    reset.textContent = "恢复自动";
    reset.hidden = !packHasManualCut(pack);
    reset.disabled = locked;
    reset.addEventListener("click", () => {
      pack.start_ms = null;
      pack.end_ms = null;
      paintTimingValues(row, pack, passage);
      flushCutSave(pi, qi, true);
    });
    box.appendChild(reset);
  }

  function stopRecording() {
    if (recorder && recorder.state === "recording") recorder.stop();
  }

  async function startRetell(pi, qi) {
    if (recording || uploading || busyKey) return;
    const blocked = recordingBlock();
    if (blocked) {
      if (report) report(blocked);
      return;
    }
    if (window.QuickbackSlice) window.QuickbackSlice.stop();
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (error) {
      if (report) report("没有拿到麦克风权限。");
      return;
    }
    const candidates = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4"];
    mimeType = candidates.find((item) => MediaRecorder.isTypeSupported(item)) || "";
    chunks = [];
    recorder = mimeType
      ? new MediaRecorder(stream, { mimeType })
      : new MediaRecorder(stream);
    recorder.ondataavailable = (event) => {
      if (event.data.size) chunks.push(event.data);
    };
    recording = { pi, qi };
    startedAt = Date.now();
    recorder.onstop = async () => {
      const durationMs = Date.now() - startedAt;
      const blob = new Blob(chunks, { type: recorder.mimeType || mimeType || "audio/webm" });
      stopStream();
      recorder = null;
      const target = recording;
      recording = null;
      render();
      if (!target) return;
      if (durationMs < 400 || blob.size < 400) {
        if (report) report("录音太短了，再说长一点。");
        return;
      }
      await uploadRetell(target.pi, target.qi, blob, durationMs);
    };
    recorder.start();
    if (report) report("");
    render();
  }

  async function uploadRetell(pi, qi, blob, durationMs) {
    if (!page || !page.question) return;
    uploading = true;
    render();
    const form = new FormData();
    form.append("audio", blob, "retell.webm");
    form.append("mime_type", blob.type || "audio/webm");
    form.append("duration_ms", String(durationMs || 0));
    try {
      const saved = await api(
        `/api/tasks/listen/${encodeURIComponent(page.question.id)}/retell/${pi}/${qi}`,
        { method: "POST", body: form },
      );
      const pack = (((page.passages || [])[pi] || {}).packs || [])[qi];
      if (pack) {
        pack.has_retell = true;
        pack.duration_ms = saved.duration_ms || durationMs || null;
        pack.retell_url = `/api/tasks/listen/${page.question.id}/retell/${pi}/${qi}`;
        pack.updated_at = saved.updated_at || String(Date.now());
      }
      if (report) report("");
      if (window.quickbackToast) window.quickbackToast("跟读已保存。");
    } catch (error) {
      if (report) report(error.message);
    } finally {
      uploading = false;
      render();
    }
  }

  async function deleteRetell(pi, qi) {
    if (!page || !page.question || recording || uploading) return;
    try {
      await api(
        `/api/tasks/listen/${encodeURIComponent(page.question.id)}/retell/${pi}/${qi}`,
        { method: "DELETE" },
      );
      const pack = (((page.passages || [])[pi] || {}).packs || [])[qi];
      if (pack) {
        pack.has_retell = false;
        pack.duration_ms = null;
        pack.retell_url = "";
      }
      if (report) report("");
      render();
    } catch (error) {
      if (report) report(error.message);
    }
  }

  function renderFooter() {
    const foot = root && root.querySelector("[data-listen-footer]");
    if (!foot || !page) return;
    foot.replaceChildren();
    const ready = allHeard();
    foot.appendChild(
      line(
        "note",
        ready
          ? "各段都听过了。跟读满意后可以完成本题。"
          : "默认不看文字。先「听这段」，再点「跟读」录音；需要时再「看文字」。",
      ),
    );
    const done = document.createElement("button");
    done.type = "button";
    done.className = "primary";
    done.dataset.listenComplete = page.question.id;
    done.disabled = !ready || Boolean(recording) || uploading;
    done.textContent = ready ? "完成本题听力" : "先听完各段";
    foot.appendChild(done);
  }

  function renderPackBody(row, pi, qi, pack) {
    const key = packKey(pi, qi);
    const open = revealed.has(key);
    let body = row.querySelector("[data-listen-body]");
    if (!body) {
      body = document.createElement("div");
      body.dataset.listenBody = "1";
      row.appendChild(body);
    }
    body.replaceChildren();
    if (open) {
      body.appendChild(line("natural", packText(pack)));
    } else {
      const mask = document.createElement("p");
      mask.className = "listen-mask";
      mask.textContent = "文字已隐藏 · 只靠听跟读";
      body.appendChild(mask);
    }
  }

  function renderRetellBar(row, pi, qi, pack) {
    let box = row.querySelector("[data-listen-retell]");
    if (!box) {
      box = document.createElement("div");
      box.dataset.listenRetell = "1";
      box.className = "listen-retell";
      row.appendChild(box);
    }
    box.replaceChildren();
    if (!pack.has_retell || !page || !page.question) return;
    const seconds = (pack.duration_ms || 0) / 1000;
    const src = retellSrc(page.question.id, pi, qi, pack.updated_at || pack.retell_url || "1");
    if (window.QuickbackPlayer) {
      const bar = window.QuickbackPlayer.create(src, "metadata", seconds);
      bar.classList.add("is-retell");
      box.appendChild(bar);
    }
  }

  function render() {
    if (!root) return;
    root.replaceChildren();
    if (!page) {
      root.appendChild(line("note", "正在读取…"));
      return;
    }
    const head = document.createElement("div");
    head.className = "section-head";
    const title = document.createElement("p");
    title.className = "kicker";
    title.textContent = "听力跟读";
    head.appendChild(title);
    root.appendChild(head);
    root.appendChild(line("note", "盲跟模式：不显示英文和中文意思。听完点「跟读」录音。"));
    if (uploading) root.appendChild(line("note", "正在保存跟读…"));

    (page.passages || []).forEach((passage, pi) => {
      const card = document.createElement("article");
      card.className = "card listen-passage";
      const meta = document.createElement("p");
      meta.className = "question-meta";
      const tag = document.createElement("span");
      tag.className = "question-tag";
      tag.textContent = passage.label || "朗读";
      meta.append(tag);
      meta.append(document.createTextNode(` · 第 ${pi + 1} 篇 · ${passage.word_count || 0} 词`));
      card.appendChild(meta);

      (passage.packs || []).forEach((pack, qi) => {
        const key = packKey(pi, qi);
        const text = packText(pack);
        const row = document.createElement("div");
        row.className = "listen-pack";
        row.dataset.packKey = key;
        const top = document.createElement("div");
        top.className = "listen-pack-head";
        const mark = document.createElement("span");
        mark.className = "listen-pack-index";
        mark.textContent = `第 ${qi + 1} 段`;
        const words = document.createElement("span");
        words.className = "listen-pack-words";
        words.textContent = `${text.split(/\s+/).filter(Boolean).length} 词`;
        top.append(mark, words);
        row.appendChild(top);
        renderPackBody(row, pi, qi, pack);
        renderTiming(row, pi, qi, pack, passage);

        const actions = document.createElement("div");
        actions.className = "echo-actions";
        const hear = document.createElement("button");
        hear.type = "button";
        hear.className = "text-btn listen-hear" + (heard.has(key) ? " is-heard" : "");
        hear.disabled = Boolean(recording) || uploading;
        hear.textContent = heard.has(key) ? "再听" : "听这段";
        hear.addEventListener("click", () => playPack(hear, passage, pi, qi, pack));

        const echo = document.createElement("button");
        echo.type = "button";
        echo.className = "text-btn listen-echo";
        const active = recording && recording.pi === pi && recording.qi === qi;
        if (active) {
          echo.textContent = "停止";
          echo.classList.add("is-recording");
          echo.addEventListener("click", () => stopRecording());
        } else if (pack.has_retell) {
          echo.textContent = "重录";
          echo.disabled = Boolean(recording) || uploading;
          echo.addEventListener("click", () => startRetell(pi, qi));
        } else {
          echo.textContent = "跟读";
          echo.disabled = Boolean(recording) || uploading;
          echo.addEventListener("click", () => startRetell(pi, qi));
        }
        actions.append(hear, echo);

        if (pack.has_retell && !(recording && recording.pi === pi && recording.qi === qi)) {
          const remove = document.createElement("button");
          remove.type = "button";
          remove.className = "text-btn";
          remove.textContent = "删除";
          remove.disabled = Boolean(recording) || uploading;
          remove.addEventListener("click", () => deleteRetell(pi, qi));
          actions.appendChild(remove);
        }

        const peek = document.createElement("button");
        peek.type = "button";
        peek.className = "text-btn";
        peek.textContent = revealed.has(key) ? "藏文字" : "看文字";
        peek.disabled = Boolean(recording);
        peek.addEventListener("click", () => {
          if (revealed.has(key)) revealed.delete(key);
          else revealed.add(key);
          renderPackBody(row, pi, qi, pack);
          peek.textContent = revealed.has(key) ? "藏文字" : "看文字";
        });
        actions.appendChild(peek);
        row.appendChild(actions);
        renderRetellBar(row, pi, qi, pack);
        if (active) row.appendChild(line("note is-recording-note", "正在跟读…再点「停止」结束。"));
        card.appendChild(row);
      });
      root.appendChild(card);
    });

    const foot = document.createElement("div");
    foot.className = "listen-footer";
    foot.dataset.listenFooter = "1";
    root.appendChild(foot);
    renderFooter();
  }

  if (root) {
    root.addEventListener("click", async (event) => {
      const target = event.target.closest("[data-listen-complete]");
      if (!target || !onDone || target.disabled) return;
      target.disabled = true;
      try {
        await api(`/api/tasks/listen/${encodeURIComponent(target.dataset.listenComplete)}/complete`, {
          method: "POST",
        });
        if (window.quickbackToast) window.quickbackToast("听力任务已完成。");
        if (onDone) await onDone();
      } catch (error) {
        target.disabled = false;
        if (report) report(error.message);
      }
    });
  }

  window.QuickbackListen = {
    async open(questionId, request, notify, afterDone) {
      if (recording) stopRecording();
      stopStream();
      api = request;
      report = notify;
      onDone = afterDone;
      page = null;
      heard = new Set();
      revealed = new Set();
      busyKey = "";
      savingCut = "";
      Object.keys(cutTimers).forEach((key) => clearTimeout(cutTimers[key]));
      cutTimers = {};
      recording = null;
      uploading = false;
      durationBySrc = {};
      render();
      page = await api(`/api/tasks/listen/${encodeURIComponent(questionId)}`);
      render();
      (page.passages || []).forEach((passage, pi) => {
        const audio = passage.audio || {};
        if (!audio.has_speech || !audio.audio_url) return;
        preparePassage(passage)
          .then(() => {
            (passage.packs || []).forEach((pack, qi) => {
              const row = root && root.querySelector(`[data-pack-key="${packKey(pi, qi)}"]`);
              renderTiming(row, pi, qi, pack, passage);
            });
          })
          .catch(() => {});
      });
    },
  };
})();
