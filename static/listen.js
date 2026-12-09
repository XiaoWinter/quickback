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

  async function playPack(button, passage, passageIndex, packIndex, text) {
    const key = packKey(passageIndex, packIndex);
    if (busyKey === key || recording || uploading) return;
    const ratios = sliceRatios(passage.en || "", text);
    if (!ratios) {
      if (report) report("切不出这一段的发音位置。");
      return;
    }
    busyKey = key;
    button.disabled = true;
    button.textContent = "准备中…";
    try {
      const src = await ensureAudio(passage);
      button.disabled = false;
      button.textContent = "再听";
      if (window.QuickbackSlice) {
        window.QuickbackSlice.play(button, src, ratios);
      }
      heard.add(key);
      button.classList.add("is-heard");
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

        const actions = document.createElement("div");
        actions.className = "echo-actions";
        const hear = document.createElement("button");
        hear.type = "button";
        hear.className = "text-btn listen-hear" + (heard.has(key) ? " is-heard" : "");
        hear.disabled = Boolean(recording) || uploading;
        hear.textContent = heard.has(key) ? "再听" : "听这段";
        hear.addEventListener("click", () => playPack(hear, passage, pi, qi, text));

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
      recording = null;
      uploading = false;
      render();
      page = await api(`/api/tasks/listen/${encodeURIComponent(questionId)}`);
      render();
    },
  };
})();
