// Installed only in the disposable benchmark page. Wrap the real handler and its synchronous calls.
export function instrument(light) {
  const probe = window.latency = {events: []};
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
    const row = event = {received: performance.now(), id: Number(message.lastEventId)};
    const previousRevision = dashboardRevision;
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
      row.kind = ("render" in row ? "state" : null) || snapshot.activity?.kind || snapshot.status;
      probe.events.push(row);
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
    const frames = new Promise(resolve => { probe.finish = resolve; });
    const requestStart = performance.now();
    const http = fetch("bench-burst?start=" + start + "&count=" + count).then(async r => {
      if (!r.ok) throw new Error("fixture returned " + r.status);
      const revisions = await r.json();
      return {revision: revisions[run], end: performance.now()};
    });
    const [frame, response] = await Promise.all([frames, http]);
    const rows = [...document.querySelectorAll("#activity [data-event-kind=activity]")];
    return {
      requestStart, httpEnd: response.end, frame, revision: response.revision, events: probe.events,
      logLength: document.querySelector("#activity").childElementCount,
      latestInLog: rows.at(-1)?.textContent.includes(String(probe.target).padStart(3, "0")),
      scrollTop: document.querySelector("#activity").scrollTop,
      tailGap: document.querySelector("#activity").scrollHeight - document.querySelector("#activity").clientHeight
        - document.querySelector("#activity").scrollTop,
    };
  };
}
