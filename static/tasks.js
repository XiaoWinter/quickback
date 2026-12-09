(function () {
  const root = document.getElementById("tasks-root");
  let api = null;
  let report = null;
  let openTask = null;
  let openListen = null;
  let view = null;

  function line(className, text) {
    const p = document.createElement("p");
    p.className = className;
    p.textContent = text;
    return p;
  }

  function renderList(items, emptyText, openAttr) {
    const list = document.createElement("section");
    list.className = "question-list";
    if (!items.length) {
      list.appendChild(line("empty", emptyText));
      return list;
    }
    items.forEach((item, index) => {
      const card = document.createElement("article");
      card.className = "card question-item task-item" + (item.done ? " is-done" : "");
      const top = document.createElement("div");
      top.className = "section-head";
      const meta = document.createElement("p");
      meta.className = "question-meta";
      const tag = document.createElement("span");
      tag.className = "question-tag";
      if (item.done) tag.textContent = "已完成";
      else tag.textContent = item.kind === "new" ? "新任务" : "到期复习";
      meta.append(tag, document.createTextNode(` · 第 ${index + 1} 题`));
      if (item.category) {
        const cat = document.createElement("span");
        cat.className = "question-tag";
        cat.textContent = item.category;
        meta.append(document.createTextNode(" · "), cat);
      }
      top.appendChild(meta);
      card.appendChild(top);
      if (item.done) {
        const body = document.createElement("div");
        body.className = "question-ielts-body";
        const en = document.createElement("p");
        en.className = "en-line";
        en.textContent = item.en || "";
        const zh = document.createElement("p");
        zh.className = "zh-line";
        zh.textContent = item.zh || "";
        body.append(en, zh);
        card.appendChild(body);
      } else {
        const open = document.createElement("button");
        open.type = "button";
        open.className = "question-open";
        open.dataset[openAttr] = item.id;
        const en = document.createElement("p");
        en.className = "en-line";
        en.textContent = item.en || "";
        const zh = document.createElement("p");
        zh.className = "zh-line";
        zh.textContent = item.zh || "";
        open.append(en, zh);
        card.appendChild(open);
      }
      list.appendChild(card);
    });
    return list;
  }

  function render() {
    if (!root) return;
    root.replaceChildren();
    if (!view) {
      root.appendChild(line("note", "正在读取…"));
      return;
    }

    const speakHead = document.createElement("div");
    speakHead.className = "section-head";
    const speakTitle = document.createElement("p");
    speakTitle.className = "kicker";
    speakTitle.textContent = "今日口语";
    speakHead.appendChild(speakTitle);
    root.appendChild(speakHead);

    const pending = view.pending_count != null
      ? view.pending_count
      : (view.items || []).filter((item) => !item.done).length;
    const speakDone = view.done_count != null
      ? view.done_count
      : (view.items || []).filter((item) => item.done).length;
    root.appendChild(
      line(
        "note",
        `从已归档题目里按遗忘曲线安排，每天锁定 ${view.min || 3}–${view.max || 5} 道；平均分达 60 才算完成。已完成 ${speakDone}，待做 ${pending}。`,
      ),
    );
    const items = view.items || [];
    if (!items.length) {
      if ((view.archived_count || 0) <= 0) {
        root.appendChild(line("empty", "还没有归档题目。先在练习里归档一道题，再回来做任务。"));
      } else {
        root.appendChild(line("empty", "今天还没有可做的口语任务。"));
      }
    } else {
      if (pending <= 0) {
        root.appendChild(line("empty", "今天的口语任务都做完了。"));
      }
      root.appendChild(renderList(items, "今天还没有可做的口语任务。", "task"));
    }

    const listenHead = document.createElement("div");
    listenHead.className = "section-head listen-section-head";
    const listenTitle = document.createElement("p");
    listenTitle.className = "kicker";
    listenTitle.textContent = "今日听力";
    listenHead.appendChild(listenTitle);
    root.appendChild(listenHead);

    const listenItems = view.listen_items || [];
    const listenPending = view.listen_pending_count != null
      ? view.listen_pending_count
      : listenItems.filter((item) => !item.done).length;
    const listenDone = view.listen_done_count != null
      ? view.listen_done_count
      : listenItems.filter((item) => item.done).length;
    root.appendChild(
      line(
        "note",
        `用进展里的修正版/地道版和练习里的多样表达，按大约几十词一段跟读。每天大约 ${view.listen_min || 2}–${view.listen_max || 3} 道。已完成 ${listenDone}，待做 ${listenPending}。`,
      ),
    );
    if (!listenItems.length) {
      if ((view.listen_ready_count || 0) <= 0) {
        root.appendChild(line("empty", "还没有可听材料。先在进展练习里答过题并生成修正版/地道版，或在练习里留下多样表达。"));
      } else {
        root.appendChild(line("empty", "今天还没有可做的听力任务。"));
      }
    } else {
      if (listenPending <= 0) {
        root.appendChild(line("empty", "今天的听力任务都做完了。"));
      }
      root.appendChild(renderList(listenItems, "今天还没有可做的听力任务。", "listenTask"));
    }
  }

  async function reload() {
    view = await api("/api/tasks/today");
    render();
  }

  if (root) {
    root.addEventListener("click", async (event) => {
      const listen = event.target.closest("[data-listen-task]");
      if (listen && openListen) {
        try {
          await openListen(listen.dataset.listenTask);
        } catch (error) {
          if (report) report(error.message);
        }
        return;
      }
      const target = event.target.closest("[data-task]");
      if (!target || !openTask) return;
      try {
        await openTask(target.dataset.task);
      } catch (error) {
        if (report) report(error.message);
      }
    });
  }

  window.QuickbackTasks = {
    async show(request, notify, onOpen, onListen) {
      api = request;
      report = notify;
      openTask = onOpen;
      openListen = onListen || null;
      view = null;
      render();
      try {
        await reload();
        if (report) report("");
      } catch (error) {
        if (report) report(error.message);
        if (root) {
          root.replaceChildren();
          root.appendChild(line("error-line", error.message));
        }
      }
    },
    async refresh() {
      if (!api) return;
      await reload();
    },
  };
})();
