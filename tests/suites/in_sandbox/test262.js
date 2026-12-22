// Prepares a realm for one test of test262, and returns the function that runs it. It is evaluated
// once, in the session whose snapshot every test starts from. What it calls later it takes now,
// since a test may replace any global.
((harness) => {
  "use strict";
  const evaluate = globalThis.__eval_code;
  const write = globalThis.__io_write;
  const script = (source, name) => evaluate(source, name, false);
  const define = (name, value) =>
    Object.defineProperty(globalThis, name, { value, writable: true, configurable: true });

  // The engine collects garbage when enough has been made, so this makes it until a cycle that only
  // a collection can free is gone.
  const { apply } = Reflect;
  const Weak = WeakRef;
  const deref = WeakRef.prototype.deref;
  const cycle = () => {
    const one = {};
    one.one = one;
    return new Weak(one);
  };
  const gc = () => {
    for (const probe = cycle(); apply(deref, probe, []); ) cycle();
  };

  const { transfer } = ArrayBuffer.prototype;
  const isDetached = Object.getOwnPropertyDescriptor(ArrayBuffer.prototype, "detached").get;

  define("print", (text) => write(1, (typeof text === "string" ? text : typeof text) + "\n"));
  define("gc", gc);
  define("$262", {
    gc,
    global: globalThis,
    createRealm() {
      throw new Error("the program has no way to make a realm");
    },
    get IsHTMLDDA() {
      throw new Error("the program has no object that looks undefined");
    },
    evalScript: (source) => script(source, "<evalScript>"),
    detachArrayBuffer(buffer) {
      if (!apply(isDetached, buffer, [])) apply(transfer, buffer, []);
      return null;
    },
  });

  const named = (error) => {
    if (error === null || typeof error !== "object") return `a ${typeof error}: ${String(error)}`;
    return `${error.constructor.name}: ${error.message}`;
  };
  const ended = (word) => write(1, `\n@${word}\n`);
  const threw = (error) => ended("threw " + named(error));
  const then = Promise.prototype.then;

  // Nothing here awaits, since a test may count each time a promise is looked at.
  const run = (test) => {
    try {
      for (const name of test.includes) script(harness[name], name);
      let module = null;
      try {
        if (test.module) module = evaluate(test.source, test.path, true);
        else script(test.source, test.path);
      } catch (error) {
        // quickjs-ng takes its own script for a module when it parses as one, else for a script.
        if (typeof test.module === "boolean" || !(error instanceof SyntaxError)) throw error;
        script(test.source, test.path);
      }
      if (module) apply(then, module, [() => ended("returned"), threw]);
      else ended("returned");
    } catch (error) {
      threw(error);
    }
  };
  // The session looks at the promise of its turn, so the test starts after that.
  const start = Promise.resolve();
  return (test) => {
    apply(then, start, [() => run(test)]);
  };
})
