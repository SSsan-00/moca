export function observeStream() {
  const observed = window.latencyStream = {messages: [], errors: [], arrival: new WeakMap()};
  const EventSource = window.EventSource;
  window.EventSource = class extends EventSource {
    constructor(url, options) {
      super(url, options);
      const run = new URL(url, location.href).searchParams.get("run_id");
      this.addEventListener("message", message => {
        const row = {run, id: Number(message.lastEventId), received: performance.now()};
        observed.arrival.set(message, row);
        observed.messages.push(row);
      });
    }
  };
  for (const name of ["error", "unhandledrejection"]) {
    window.addEventListener(name, () => observed.errors.push(name));
  }
}

// Installed only in the disposable benchmark page. Wrap the real handler and its synchronous calls.
export function instrument(light) {
  const probe = window.latency = {events: []};
  const observed = window.latencyStream;
  let event;
  function timed(key, fn) {
    return function (...args) {
      if (!event) return fn.apply(this, args);
      const start = performance.now();
      try { return fn.apply(this, args); }
      finally { event[key] = (event[key] || 0) + performance.now() - start; }
    };
  }
  if (!light) {
    render = timed("render", render);
    syncActions = timed("syncActions", syncActions);
    renderElapsed = timed("elapsed", renderElapsed);
    renderTokens = timed("tokens", renderTokens);
    addEvent = timed("stateLog", addEvent);
    addActivity = timed("activity", addActivity);
    appendEvent = timed("append", appendEvent);
  }
  const parse = JSON.parse, stringify = JSON.stringify;
  const handler = receiveProgress;
  receiveProgress = function (message) {
    const arrival = observed.arrival.get(message);
    const row = event = {received: arrival?.received, handlerStart: performance.now(), id: Number(message.lastEventId)};
    const previousRevision = dashboardRevision;
    const before = snapshot;
    try {
      if (!light) {
        let comparisons = 0;
        JSON.parse = timed("parse", parse);
        JSON.stringify = (...args) => {
          const start = performance.now();
          const result = stringify(...args);
          // The first two stringify calls are the previous/current state comparison in receiveProgress.
          if (comparisons++ < 2) row.compare = (row.compare || 0) + performance.now() - start;
          return result;
        };
      }
      handler(message);
      row.domEnd = performance.now();
      if (row.id !== dashboardRevision || dashboardRevision === previousRevision) return;
      row.run = snapshot.run_id;
      row.operation = snapshot.operation_id;
      row.sequence = snapshot.activity?.sequence;
      const usage = snapshot.token_usage?.[0];
      const beforeUsage = before.token_usage?.[0];
      row.kind = Boolean(before.stop_requested) !== Boolean(snapshot.stop_requested) ? "stop"
        : before.current_capsule !== snapshot.current_capsule ? "capsule"
        : usage?.input !== beforeUsage?.input || usage?.output !== beforeUsage?.output ? "usage"
        : ("render" in row ? "state" : null) || snapshot.activity?.kind || snapshot.status;
      if (usage && (document.querySelector("#run-token-counts").hidden
          || document.querySelector("#run-token-input").textContent !== usage.input.toLocaleString("ja-JP")
          || document.querySelector("#run-token-output").textContent !== usage.output.toLocaleString("ja-JP"))) {
        throw new Error("Usage in dashboard does not match the fixture state");
      }
      row.usage = usage?.input ?? null;
      row.stop = Boolean(snapshot.stop_requested);
      row.capsule = snapshot.current_capsule;
      if (row.stop && (document.querySelector("#stop").hidden || !document.querySelector("#stop").disabled)) {
        throw new Error("Stop state was not rendered");
      }
      if (Number.isInteger(snapshot.completed_capsules)
          && document.querySelector("#checked-count").textContent !== `${snapshot.completed_capsules} / ${snapshot.context_capsules}`) {
        throw new Error("Capsule count was not rendered");
      }
      probe.events.push(row);
    } catch (error) {
      observed.errors.push("handler");
      probe.fail?.(error);
      throw error;
    } finally {
      if (!light) { JSON.parse = parse; JSON.stringify = stringify; }
      event = null;
    }
    if (row.sequence === probe.target && row.run === probe.run && row.operation === probe.operation) {
      const finish = probe.finish;
      requestAnimationFrame(() => requestAnimationFrame(() => finish(performance.now())));
    }
  };
  probe.burst = async (start, count, run) => {
    probe.events = [];
    probe.target = start + count - 1;
    probe.run = run;
    probe.operation = snapshot.operation_id;
    const firstRevision = dashboardRevision + 1;
    const firstMessage = observed.messages.length;
    const frames = new Promise((resolve, reject) => { probe.finish = resolve; probe.fail = reject; });
    const requestStart = performance.now();
    const http = fetch("bench-burst?start=" + start + "&count=" + count).then(async r => {
      if (!r.ok) throw new Error("fixture returned " + r.status);
      const revisions = await r.json();
      return {revision: revisions[run], end: performance.now()};
    });
    let frame, response;
    try {
      [frame, response] = await Promise.all([frames, http]);
    } finally {
      probe.target = probe.finish = probe.fail = undefined;
    }
    const rows = [...document.querySelectorAll("#activity [data-event-kind=activity]")];
    return {
      requestStart, httpEnd: response.end, frame, firstRevision, revision: response.revision, events: probe.events,
      messages: observed.messages.slice(firstMessage), errors: observed.errors.slice(),
      logLength: document.querySelector("#activity").childElementCount,
      latestInLog: rows.at(-1)?.textContent.includes(String(start + count - 1).padStart(3, "0")),
      scrollTop: document.querySelector("#activity").scrollTop,
      tailGap: document.querySelector("#activity").scrollHeight - document.querySelector("#activity").clientHeight
        - document.querySelector("#activity").scrollTop,
    };
  };
}
