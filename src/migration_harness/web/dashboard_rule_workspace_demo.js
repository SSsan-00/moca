(() => {
  if (document.documentElement.hasAttribute("data-live")) return;

  const original = "# 注文ステータス\n- 確定済みの注文は取り消せない。\n";
  const addition = "- ただし決済前は、担当者が理由を記録した場合に限り取り消せる。\n";
  let registered = [{source: "orders", name: "orders.md", text: original, usage: "required", description: ""}];
  let registeredPreview = {name: "orders.md", text: original};
  const drafts = new Map();
  let sequence = 0;
  let pendingTurn;
  let stopError;
  let showUnconfirmedStop = true;
  const snapshot = draft => structuredClone(stopError ? {...draft, stop_error: stopError} : draft);

  function diffFile(before, after, name) {
    if (before === after) return "";
    const lines = text => text.match(/[^\n]*\n|[^\n]+$/g) || [];
    const old = lines(before), next = lines(after);
    let start = 0, oldEnd = old.length, newEnd = next.length;
    while (start < oldEnd && start < newEnd && old[start] === next[start]) start++;
    while (oldEnd > start && newEnd > start && old[oldEnd - 1] === next[newEnd - 1]) { oldEnd--; newEnd--; }
    const a = old.slice(start, oldEnd), b = next.slice(start, newEnd);
    const result = old.slice(0, start).map(line => [" ", line]);
    let grouped = false;
    if (!a.length || !b.length) {
      for (const line of a) result.push(["-", line]);
      for (const line of b) result.push(["+", line]);
    } else if (a.length * b.length <= 250_000) {
      const lcs = Array.from({length: a.length + 1}, () => new Uint32Array(b.length + 1));
      for (let i = a.length - 1; i >= 0; i--) for (let j = b.length - 1; j >= 0; j--) {
        lcs[i][j] = a[i] === b[j] ? lcs[i + 1][j + 1] + 1 : Math.max(lcs[i + 1][j], lcs[i][j + 1]);
      }
      let i = 0, j = 0;
      while (i < a.length || j < b.length) {
        if (i < a.length && j < b.length && a[i] === b[j]) { result.push([" ", a[i++]]); j++; }
        else if (i < a.length && (j === b.length || lcs[i + 1][j] >= lcs[i][j + 1])) result.push(["-", a[i++]]);
        else result.push(["+", b[j++]]);
      }
    } else {
      grouped = true;
      for (const line of a) result.push(["-", line]);
      for (const line of b) result.push(["+", line]);
    }
    for (let i = oldEnd; i < old.length; i++) result.push([" ", old[i]]);
    return `--- before/${name}\n+++ after/${name}\n@@ -1,${old.length} +1,${next.length} @@\n`
      + (grouped ? "\\ 変更範囲が大きいため、変更前後をまとめて表示します。\n" : "")
      + result.map(([prefix, line]) => prefix + line + (line.endsWith("\n") ? "" : "\n\\ No newline at end of file\n")).join("");
  }

  function beginTurn(draft, instruction) {
    const newSession = !draft.messages.some(message => message.role === "junie");
    draft.messages.push({role: "operator", text: instruction || "注文取消のルールを整理して"});
    delete draft.proposal;
    draft.live = {status: "running", text: "（デモ）サンプルの回答を準備しています。"};
    const timer = setTimeout(() => {
      pendingTurn = undefined;
      draft.messages.push({role: "junie", text: "（サンプル応答）通常の取消禁止と、決済前の例外を分ける案です。例外を適用する条件と、理由の記録は残します。"});
      draft.proposal = {source: draft.files[0].source, text: addition};
      draft.live = {status: "ready", new_session: newSession};
      draft.revision++;
    }, 3000);
    pendingTurn = {draft, timer};
  }

  window.harnessRuleWorkspaceDemo = (query, action) => {
    if (!action && query?.registered === "1") return {registered: {...registeredPreview}};
    if (!action && !query?.id) {
      const available = [...drafts.values()].filter(draft => !draft.applied)
        .map(draft => ({id: draft.id, files: draft.files.length}));
      return {drafts: available, stop_error: stopError};
    }
    if (action?.action === "retry-stop") {
      if (!stopError) throw Error("再確認が必要なデモのセッションはありません。");
      stopError = undefined;
      const draft = drafts.get(action.id);
      return draft ? snapshot(draft) : {};
    }
    if (action?.action === "start") {
      if (stopError || pendingTurn) throw Error(stopError || "先に相談を停止してください。");
      const id = "demo-" + String(++sequence).padStart(3, "0");
      const draft = {id, revision: 0, applied: false, baseline: registered,
        files: registered.map(item => ({...item})), messages: [], unresolved: []};
      drafts.set(id, draft);
      return snapshot(draft);
    }
    const draft = drafts.get(action?.id ?? query?.id);
    if (!draft || draft.applied) throw Error("デモの下書きがありません。");
    const entry = draft.files.find(item => item.source === (action?.source ?? query?.source));
    if (!action) return query.source ? {text: entry.text, revision: draft.revision} : snapshot(draft);
    if (action.action === "stop") {
      if (pendingTurn?.draft !== draft) throw Error("停止するデモの相談がありません。");
      clearTimeout(pendingTurn.timer);
      pendingTurn = undefined;
      draft.live = null;
      if (showUnconfirmedStop) {
        showUnconfirmedStop = false;
        stopError = "（デモ）Junieの終了を確認できません。終了を再確認してから相談を再開してください。";
      }
      return snapshot(draft);
    }
    if (stopError || pendingTurn) throw Error(stopError || "相談が終わってから操作してください。");
    if (["preview", "apply"].includes(action.action) && draft.baseline !== registered) {
      throw Error("登録済みのルールが更新されました。新しい下書きに取り込み直してください。");
    }

    let acceptedEdit;
    switch (action.action) {
      case "edit":
        if (entry) entry.text = action.text;
        else {
          if (!action.name?.trim()) throw Error("ファイル名を入力してください。");
          draft.files.push({source: `${draft.id}-${draft.revision}`, name: action.name, text: action.text,
            usage: "required", description: ""});
        }
        acceptedEdit = {id: action.save_id, source: entry?.source ?? draft.files.at(-1).source};
        break;
      case "classification":
        if (!entry) throw Error("原文を選んでください。");
        entry.usage = action.usage;
        entry.description = action.description;
        break;
      case "model":
        draft.junie_model = action.model || null;
        draft.junie_effort = action.effort || null;
        break;
      case "message":
      case "optimize":
        beginTurn(draft, action.text);
        break;
      case "accept":
        if (draft.proposal) {
          const target = draft.files.find(item => item.source === draft.proposal.source);
          if (!target.text.includes(addition)) target.text = target.text.trimEnd() + "\n" + addition;
          draft.proposal = null;
        }
        break;
      case "preview": {
        const baseline = new Map(draft.baseline.map(item => [item.source, item]));
        const generated = `.rule-workspace/${draft.id}/published/generated/`;
        const part = item => ({source: item.source, start: 1, end: Math.max(1, item.text.trimEnd().split("\n").length)});
        const rules = [{destination: generated + "Agent.md", usage: "required", description: "",
          parts: draft.files.filter(item => item.usage === "required").map(part)}];
        for (const [index, item] of draft.files.entries()) {
          if (item.usage === "reference") rules.push({
            destination: generated + "details/rule-" + String(index + 1).padStart(4, "0") + ".md",
            usage: item.usage, description: item.description, parts: [part(item)],
          });
        }
        const toml = rule => "[[project.migration_rules]]\npath = " + JSON.stringify(rule.destination)
          + "\nusage = " + JSON.stringify(rule.usage) + (rule.description ? "\ndescription = " + JSON.stringify(rule.description) : "");
        draft.preview = {
          token: String(draft.revision),
          text_diff: draft.files.map(item => diffFile(baseline.get(item.source)?.text || "", item.text, item.name)).join(""),
          toml_diff: rules.map(toml).join("\n\n"),
          rules,
        };
        break;
      }
      case "apply":
        if (!draft.preview || action.preview !== draft.preview.token || !action.confirmed) {
          throw Error("差分を確認してから適用してください。");
        }
        registered = draft.files;
        registeredPreview = {name: "Agent.md", text: ["# 必須の移行ルール",
          ...registered.filter(item => item.usage === "required").map(item => item.text)].join("\n\n")};
        draft.applied = true;
        break;
      default:
        throw Error("この操作はデモでは使えません。");
    }
    if (!["preview", "apply"].includes(action.action)) draft.preview = null;
    draft.revision++;
    return snapshot(acceptedEdit ? {...draft, accepted_edit: acceptedEdit} : draft);
  };
})();
