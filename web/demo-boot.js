/* Static demo boot: start Pyodide (CPython compiled to WebAssembly, vendored in ./pyodide),
   load the project's pure-Python packages from app.zip and expose app.demo.facade to the dashboard. */
(function () {
  "use strict";

  function loadScript(src) {
    return new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = src;
      s.onload = resolve;
      s.onerror = () => reject(new Error(`failed to load ${src}`));
      document.head.appendChild(s);
    });
  }

  window.AdFlowDemoBoot = async function (progress) {
    progress("Loading Python (WebAssembly)…");
    const base = window.ADFLOW_PYODIDE_BASE || "pyodide/";
    await loadScript(base + "pyodide.js");
    const py = await window.loadPyodide({ indexURL: base });
    progress("Loading AdFlow code…");
    const zip = await (await fetch("app.zip")).arrayBuffer();
    py.unpackArchive(zip, "zip", { extractDir: "/home/pyodide/adflow" });
    py.runPython("import sys, json; sys.path.insert(0, '/home/pyodide/adflow'); import app.demo.facade as facade");
    // Calls go through runPythonAsync so coroutines run on Pyodide's event loop; one call at a time.
    let queue = Promise.resolve();
    const call = (fn, ...args) => {
      const run = async () => {
        py.globals.set("_args_json", JSON.stringify(args));
        const out = await py.runPythonAsync(`await facade.${fn}(*json.loads(_args_json))`);
        return JSON.parse(out);
      };
      const p = queue.then(run, run);
      queue = p.catch(() => {});
      return p;
    };
    progress("Simulating 11 days of ad delivery, leads and platform reports…");
    const now = new Date();
    const local = new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
    await call("init", local);
    return {
      demo: true,
      init: async () => call("plans"),
      tick: (minutes) => call("tick", minutes),
      clock: async () => ({}),
      pacing: () => call("pacing"),
      funnel: () => call("funnel"),
      reconciliation: () => call("reconciliation"),
      incidents: () => call("incidents"),
      resolve: (id) => call("resolve", id),
      rebalance: () => call("rebalance"),
      attack: (ext) => call("attack", ext),
      sandboxState: () => call("sandbox_state"),
      recentSpend: () => call("recent_spend"),
      recentLeads: () => call("recent_leads"),
      sync: () => call("tick", 5),
    };
  };
})();
