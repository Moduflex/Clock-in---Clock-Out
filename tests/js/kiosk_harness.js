/* Drives kiosk.js under Node with a stubbed DOM and fake timers.
 *
 * The question being answered: does the hands-free state machine only ever
 * commit an entry when the countdown is allowed to finish, and does Cancel
 * genuinely prevent it? That logic lives in browser code the pytest suite
 * cannot reach, and it is the client half of the "do not clock people out as
 * they walk past" guarantee.
 */
const fs = require("fs");
const path = require("path");

const APP = path.resolve(__dirname, "..", "..", "app", "static", "js");

// --- minimal DOM ----------------------------------------------------------
let scenePixel = 0;
const els = {};
function mkEl(id) {
  return {
    id, textContent: "", innerHTML: "", className: "",
    hidden: false, disabled: false, style: {},
    _handlers: {},
    addEventListener(ev, fn) { (this._handlers[ev] = this._handlers[ev] || []).push(fn); },
    click() { (this._handlers.click || []).forEach((f) => f()); },
    srcObject: null, videoWidth: 640, videoHeight: 480, width: 0, height: 0,
    play: () => Promise.resolve(),
    getContext: () => ({
      drawImage() {},
      getImageData: (x, y, w, h) => ({ data: new Uint8ClampedArray(w * h * 4).fill(scenePixel) }),
    }),
    toDataURL: () => "data:image/jpeg;base64,AAAA",
  };
}
["kiosk-video","kiosk-hint","scan-btn","scan-in","scan-out","cancel-btn","kiosk-result",
 "result-name","result-action","result-time","result-detail","onsite","kiosk-clock",
 "kiosk-date","kiosk-mode"].forEach((id) => (els[id] = mkEl(id)));

global.document = {
  getElementById: (id) => els[id] || (els[id] = mkEl(id)),
  createElement: () => mkEl("canvas"),
  addEventListener() {},
};

// --- fake timers -----------------------------------------------------------
let now = 0, seq = 0;
const timers = new Map();
global.setTimeout = (fn, ms) => { const id = ++seq; timers.set(id, { fn, at: now + (ms || 0), every: 0 }); return id; };
global.setInterval = (fn, ms) => { const id = ++seq; timers.set(id, { fn, at: now + (ms || 0), every: ms || 1 }); return id; };
global.clearTimeout = (id) => timers.delete(id);
global.clearInterval = global.clearTimeout;

const flush = async () => { for (let i = 0; i < 12; i++) await new Promise((r) => process.nextTick(r)); };

/* Step time forward in 10ms slices, flushing microtasks so promise chains that
 * depend on timers actually progress. */
async function advance(ms) {
  const target = now + ms;
  while (now < target) {
    const step = Math.min(10, target - now);
    now += step;
    const due = [...timers.entries()].filter(([, t]) => t.at <= now).sort((a, b) => a[1].at - b[1].at);
    for (const [id, t] of due) {
      if (t.every) { t.at = now + t.every; } else { timers.delete(id); }
      t.fn();
      await flush();
    }
    await flush();
  }
}

async function advanceUntil(label, cond, maxMs = 20000) {
  let waited = 0;
  while (waited < maxMs) {
    if (cond()) return true;
    await advance(50);
    waited += 50;
  }
  return cond();
}

// --- fake network ----------------------------------------------------------
const calls = [];
let identifyReply = null;
let faceOverride = null;   // null = follow the scene
global.fetch = (url, opts) => {
  calls.push({ url, body: opts && opts.body ? JSON.parse(opts.body) : null });
  let payload = { ok: true, count: 0 };
  if (url.includes("identify")) {
    /* The real detector only reports a face when somebody is actually in frame,
     * so the stub must couple the two. Letting it claim a face over an empty
     * scene made the idle safety poll look like a bug when it was working. */
    var faceVisible = faceOverride === null ? scenePixel >= 50 : faceOverride;
    payload = faceVisible
      ? identifyReply
      : { ok: false, code: "no_face", message: "No face was found." };
  }
  else if (url.includes("commit")) {
    /* Echo back whatever the last identify offered, as the real server does.
     * Hardcoding a direction here once masked a genuine result: the screen
     * showed "Clocked IN" for what was actually a clock-out. */
    payload = {
      ok: true, recorded: true,
      direction: (identifyReply && identifyReply.direction) || "in",
      employee: (identifyReply && identifyReply.employee) ||
        { id: 7, name: "Sam Fletcher", first_name: "Sam" },
      occurred_at: "07:31:02", occurred_on: "Monday 19 August 2026",
    };
  }
  return Promise.resolve({ json: () => Promise.resolve(payload) });
};

// Node >=21 exposes `navigator` as a read-only accessor, so a plain assignment
// is silently ignored. defineProperty is required to stub it.
Object.defineProperty(globalThis, "navigator", {
  value: { mediaDevices: { getUserMedia: () => Promise.resolve({ getTracks: () => [] }) } },
  writable: true, configurable: true,
});
global.window = global;
const RealDate = Date;
global.Date = class extends RealDate {
  constructor(...a) { super(...(a.length ? a : [now])); }
  static now() { return now; }
};

/* Mirrors the shipped defaults in app/config.py. */
global.KIOSK_CONFIG = {
  token: "tok", scanUrl: "/api/kiosk/scan", identifyUrl: "/api/kiosk/identify",
  commitUrl: "/api/kiosk/commit", onsiteUrl: "/api/kiosk/onsite",
  frames: 3, autoMode: true, confirmSeconds: 2, pollMs: 600,
  presenceMs: 200, presenceThreshold: 7.0,
  autoFrames: 2, frameGapMs: 300, minIntervalSeconds: 10, captureMaxWidth: 960,
  departureMs: 900, rearmSeconds: 30, debug: true,
  latchedPollMs: 1500, idlePollMs: 4000,
};
eval(fs.readFileSync(path.join(APP, "capture.js"), "utf8"));
eval(fs.readFileSync(path.join(APP, "kiosk.js"), "utf8"));

const commits = () => calls.filter((c) => c.url.includes("commit")).length;
const clockNow = () => now;
const nameEl = () => els["result-name"].textContent;
/* Reaches into kiosk.js's diagnostics via the debug overlay text, which is the
 * only place the re-arm reason is exposed. */
function lastRearmReasonSeen() {
  const m = /last re-arm: ([^\]]+)/.exec(els["kiosk-debug"].textContent || "");
  return m ? m[1] : "?";
}
const identifies = () => calls.filter((c) => c.url.includes("identify")).length;
const name = () => els["result-name"].textContent;
const action = () => els["result-action"].innerHTML;

const results = [];
function check(label, ok, extra) {
  results.push({ label, ok: !!ok });
  console.log(`${ok ? "PASS" : "FAIL"}  ${label}${extra ? "   [" + extra + "]" : ""}`);
}

const pendingIn = {
  ok: true, code: "pending", pending: true, confirm_token: "signed.token",
  confirm_seconds: 2, direction: "in",
  employee: { id: 7, name: "Sam Fletcher", first_name: "Sam" },
};

(async () => {
  identifyReply = pendingIn;

  // 1. Empty scene: no traffic at all.
  await advance(3000);
  check("empty scene: no identify, no commit, screen idle",
        identifies() === 0 && commits() === 0 && name() === "Ready", `name="${name()}"`);

  // 2. Somebody arrives -> identify, and a countdown starts.
  scenePixel = 200;
  await advanceUntil("countdown", () => name() === "Sam Fletcher");
  check("arrival triggers identify", identifies() >= 1, `identifies=${identifies()}`);
  check("countdown announces the name and direction",
        name() === "Sam Fletcher" && action().includes("Clocking IN"), `action="${action()}"`);
  check("Cancel is offered during the countdown", els["cancel-btn"].hidden === false);
  check("Cancel takes the Scan button's place rather than adding a row",
        els["scan-btn"].hidden === true);
  check("NOTHING is committed while the countdown runs", commits() === 0, `commits=${commits()}`);

  // 3. Let it finish -> exactly one commit.
  await advanceUntil("recorded", () => action().includes("Clocked IN"), 8000);
  check("countdown finishing commits exactly once", commits() === 1, `commits=${commits()}`);
  check("the recorded entry is shown", action().includes("Clocked IN"), `action="${action()}"`);
  check("Scan is back once the countdown is over",
        els["scan-btn"].hidden === false && els["cancel-btn"].hidden === true);
  const commitBody = calls.filter((c) => c.url.includes("commit")).pop().body;
  check("commit sends the signed token, not an employee id",
        commitBody.confirm_token === "signed.token" && commitBody.employee_id === undefined,
        JSON.stringify(commitBody));

  // 4. Cancel path: a second person, cancelled mid-countdown.
  scenePixel = 0;
  await advance(12000);                       // they leave; screen returns to idle
  const beforeCancel = commits();
  identifyReply = {
    ok: true, code: "pending", pending: true, confirm_token: "signed.token2",
    confirm_seconds: 2, direction: "out",
    employee: { id: 9, name: "Ada Reed", first_name: "Ada" },
  };
  scenePixel = 220;
  const started = await advanceUntil("second countdown", () => name() === "Ada Reed");
  check("a second person starts their own countdown", started, `name="${name()}"`);
  check("clocking OUT is announced clearly", action().includes("Clocking OUT"), `action="${action()}"`);

  els["cancel-btn"].click();
  scenePixel = 0;                             // they walk away
  await advance(15000);                       // far past when it would have fired
  check("CANCEL PREVENTS THE COMMIT",
        commits() === beforeCancel, `commits before=${beforeCancel} after=${commits()}`);
  check("Cancel hides the Cancel button", els["cancel-btn"].hidden === true);

  // 5. A second sighting after a departure simply clocks the other way. There
  //    is no "already clocked" refusal any more - the kiosk is a plain toggle.
  const beforeToggle = commits();
  scenePixel = 0;
  await advance(12000);
  identifyReply = {
    ok: true, code: "pending", pending: true, confirm_token: "tok-toggle",
    confirm_seconds: 2, direction: "out",
    employee: { id: 11, name: "Sam Fletcher", first_name: "Sam" },
  };
  scenePixel = 240;
  const toggled = await advanceUntil(
    "toggle", () => commits() === beforeToggle + 1, 15000);
  check("a later sighting toggles rather than refusing", toggled,
        `commits=${commits()} (was ${beforeToggle})`);
  check("no 'already clocked' wording appears anywhere",
        !/already clocked/i.test(action() + " " + els["kiosk-hint"].textContent),
        `action="${action()}"`);

  // 6. An unrecognised face must stay silent (no screen churn, no commit).
  scenePixel = 0;
  await advance(12000);
  const beforeUnknown = commits();
  identifyReply = { ok: false, code: "not_recognised", message: "Face not recognised." };
  scenePixel = 210;
  await advance(6000);
  check("an unknown face commits nothing", commits() === beforeUnknown, `commits=${commits()}`);
  check("an unknown face does not show a scary error",
        !action().toLowerCase().includes("not recorded"), `action="${action()}"`);

  check("hands-free uploads the lean frame count",
        (calls.find((c) => c.url.includes("identify")).body.frames || []).length === 2,
        `frames=${(calls.find((c) => c.url.includes("identify")).body.frames || []).length}`);

  // 7. Repeated misses must eventually tell the person what would help, rather
  //    than leaving them watching a screen that looks inert.
  check("repeated misses produce an actionable hint",
        /not recognised|face the camera|closer|hold still|see the office/i
          .test(els["kiosk-hint"].textContent),
        `hint="${els["kiosk-hint"].textContent}"`);

  // 8. THE TOGGLE. Clocked in, then: standing still must NOT clock again, but
  //    leaving and coming back must clock the other way.
  scenePixel = 0;
  await advance(15000);                       // reset to a clean idle state
  calls.length = 0;

  identifyReply = {
    ok: true, code: "pending", pending: true, confirm_token: "tok-in",
    confirm_seconds: 2, direction: "in",
    employee: { id: 42, name: "Rhys Morgan", first_name: "Rhys" },
  };
  scenePixel = 205;                           // Rhys arrives
  await advanceUntil("clocked in", () => action().includes("Clocked IN"), 12000);
  const afterIn = commits();
  check("arriving clocks you IN", afterIn === 1, `commits=${afterIn}`);

  // Rhys stays put, reading the screen. Server would now offer "out".
  identifyReply = {
    ok: true, code: "pending", pending: true, confirm_token: "tok-out",
    confirm_seconds: 2, direction: "out",
    employee: { id: 42, name: "Rhys Morgan", first_name: "Rhys" },
  };
  await advance(20000);                       // still standing there, within re-arm
  check("standing still does not immediately clock you out again",
        commits() === afterIn, `commits=${commits()} (expected ${afterIn})`);
  check("the screen asks them to step away",
        /step away/i.test(els["kiosk-hint"].textContent),
        `hint="${els["kiosk-hint"].textContent}"`);

  // Rhys walks away...
  scenePixel = 0;
  await advance(4000);
  check("walking away commits nothing by itself", commits() === afterIn);

  // ...and comes back. This must clock him OUT.
  scenePixel = 205;
  const cameBack = await advanceUntil(
    "clocked out", () => action().includes("Clocked OUT"), 12000);
  check("COMING BACK CLOCKS YOU OUT", cameBack && commits() === afterIn + 1,
        `commits=${commits()} action="${action()}"`);

  // 9. THE FAILURE THAT WAS REPORTED: somebody still standing at the kiosk after
  //    clocking IN was shown "Clocking OUT 1" and clocked straight back out. The
  //    old 30-second re-arm released them while they stood there. Being
  //    recognised must keep them held, however long they stay.
  scenePixel = 0;
  await advance(20000);
  calls.length = 0;
  identifyReply = {
    ok: true, code: "pending", pending: true, confirm_token: "tok-a",
    confirm_seconds: 2, direction: "in",
    employee: { id: 77, name: "Owen Pryce", first_name: "Owen" },
  };
  scenePixel = 215;                           // arrives and NEVER leaves
  await advanceUntil("first", () => commits() === 1, 12000);
  check("clocks once while permanently in frame", commits() === 1, `commits=${commits()}`);

  identifyReply = {
    ok: true, code: "pending", pending: true, confirm_token: "tok-b",
    confirm_seconds: 2, direction: "out",
    employee: { id: 77, name: "Owen Pryce", first_name: "Owen" },
  };
  await advance(90000);                       // three times the old re-arm
  check("STAYING AT THE KIOSK AFTER CLOCKING IN NEVER OFFERS A CLOCK-OUT",
        commits() === 1 && !action().includes("Clocking OUT"),
        `commits=${commits()} action="${action()}"`);
  check("the screen says what to do instead",
        /step away/i.test(els["kiosk-hint"].textContent),
        `hint="${els["kiosk-hint"].textContent}"`);

  // 9b. ...yet the kiosk can never get stuck. Owen leaves through a scene that
  //     never empties - presence always reads "somebody there" and the server
  //     sees only an unknown face - so neither departure signal fires. Going
  //     unrecognised for AUTO_REARM_SECONDS releases him...
  identifyReply = { ok: false, code: "not_recognised", message: "Face not recognised." };
  const released = await advanceUntil(
    "unseen release", () => lastRearmReasonSeen() === "timeout", 45000);
  check("SOMEBODY UNRECOGNISED FOR AUTO_REARM_SECONDS IS RELEASED",
        released && commits() === 1, `reason=${lastRearmReasonSeen()} commits=${commits()}`);

  //     ...so when he comes back later, he is clocked OUT.
  identifyReply = {
    ok: true, code: "pending", pending: true, confirm_token: "tok-c",
    confirm_seconds: 2, direction: "out",
    employee: { id: 77, name: "Owen Pryce", first_name: "Owen" },
  };
  const backOut = await advanceUntil("back out", () => commits() === 2, 15000);
  check("and coming back after that clocks him out", backOut, `commits=${commits()}`);

  // 10. The reported unpredictability: the grey-difference presence check is one
  //     fragile threshold, and when it never reports an empty scene the kiosk
  //     used to stay latched. The face detector is the reliable authority, so a
  //     "no face" answer must re-arm even while presence insists somebody is there.
  scenePixel = 0; faceOverride = null;
  await advance(20000);
  calls.length = 0;
  identifyReply = {
    ok: true, code: "pending", pending: true, confirm_token: "tok-1",
    confirm_seconds: 2, direction: "in",
    employee: { id: 91, name: "Elin Vaughan", first_name: "Elin" },
  };
  scenePixel = 210;
  await advanceUntil("in", () => commits() === 1, 12000);
  check("clocked in (fragile-presence scenario)", commits() === 1);

  /* She has left, but the presence check still reads "somebody there" - a
   * doorway that never clears, or a threshold set too low. Only the server can
   * tell us the truth. */
  faceOverride = false;
  const rearmedByServer = await advanceUntil(
    "server rearm", () => lastRearmReasonSeen() === "no face", 15000);
  check("RE-ARMS ON THE SERVER SEEING NO FACE, EVEN IF PRESENCE DISAGREES",
        rearmedByServer, `reason=${lastRearmReasonSeen()}`);

  // 11. And the reverse: presence says empty but somebody really is standing
  //     there (dark clothing, awkward angle). The slow safety poll must find them.
  scenePixel = 0;            // presence: empty
  faceOverride = true;       // but a face really is in front of the camera
  identifyReply = {
    ok: true, code: "pending", pending: true, confirm_token: "tok-2",
    confirm_seconds: 2, direction: "out",
    employee: { id: 91, name: "Elin Vaughan", first_name: "Elin" },
  };
  const foundAnyway = await advanceUntil("idle poll", () => commits() === 2, 20000);
  check("IDLE POLL CLOCKS SOMEBODY THE PRESENCE CHECK CANNOT SEE",
        foundAnyway && commits() === 2, `commits=${commits()}`);

  // 12. A queue at shift change: the scene never empties between two people, so
  //     the second must still be able to clock.
  faceOverride = true; scenePixel = 210;
  await advance(12000);
  const beforeQueue = commits();
  identifyReply = {
    ok: true, code: "pending", pending: true, confirm_token: "tok-3",
    confirm_seconds: 2, direction: "in",
    employee: { id: 92, name: "Dafydd Lloyd", first_name: "Dafydd" },
  };
  const served = await advanceUntil(
    "queue", () => commits() === beforeQueue + 1, 20000);
  check("THE NEXT PERSON IN A QUEUE IS SERVED WITHOUT THE SCENE EMPTYING",
        served, `commits=${commits()} (was ${beforeQueue})`);

  // 13. THE REPORTED FAILURE: while one person's result is on screen, nobody else
  //     could clock. The result display lasts 6 seconds, so a queue stalled for
  //     6 seconds per person. Showing a result must not stop scanning.
  scenePixel = 0; faceOverride = null;
  await advance(20000);
  calls.length = 0;

  identifyReply = {
    ok: true, code: "pending", pending: true, confirm_token: "tok-A",
    confirm_seconds: 2, direction: "in",
    employee: { id: 501, name: "Alys Bowen", first_name: "Alys" },
  };
  scenePixel = 205;
  await advanceUntil("A clocked", () => action().includes("Clocked IN"), 12000);
  const afterA = commits();
  check("first person clocked", afterA === 1, `commits=${afterA}`);
  check("their result is on screen", action().includes("Clocked IN"));

  /* Second person steps up immediately, well inside the 6s result window, and
   * the scene never empties between them. */
  const tBefore = clockNow();
  identifyReply = {
    ok: true, code: "pending", pending: true, confirm_token: "tok-B",
    confirm_seconds: 2, direction: "in",
    employee: { id: 502, name: "Bryn Davies", first_name: "Bryn" },
  };
  const servedB = await advanceUntil(
    "B clocked", () => commits() === afterA + 1, 20000);
  const waited = clockNow() - tBefore;

  check("SECOND PERSON CLOCKS WHILE THE FIRST RESULT IS STILL SHOWING",
        servedB, `commits=${commits()} (was ${afterA})`);
  /* Most of the remaining wait is the countdown itself, which must still happen:
   * it is the only chance to cancel. So this pins both ends - promptly served,
   * but not without the confirmation pause. */
  check("they do not wait for the result screen to clear",
        servedB && waited < 4000,
        `waited ${waited}ms (result window is 6000ms)`);
  check("the confirmation countdown still ran for them",
        waited >= 2000, `waited ${waited}ms, countdown is 2000ms`);
  check("the screen now shows the second person",
        /Bryn|Clocked/.test(nameEl() + " " + action()),
        `name="${nameEl()}" action="${action()}"`);

  // 14. ...and serving Bryn released nobody. Alys is still standing there, so
  //     when the camera picks her out again she must not be offered a clock-out.
  identifyReply = {
    ok: true, code: "pending", pending: true, confirm_token: "tok-A2",
    confirm_seconds: 2, direction: "out",
    employee: { id: 501, name: "Alys Bowen", first_name: "Alys" },
  };
  const beforeAlysAgain = commits();
  await advance(20000);
  check("THE FIRST PERSON IN A QUEUE STAYS HELD AFTER THE NEXT ONE CLOCKS",
        commits() === beforeAlysAgain && !action().includes("Clocking OUT"),
        `commits=${commits()} action="${action()}"`);

  // 15. Cancel means "not now": a person who cancels and stays put must not see
  //     the same countdown start again a moment later. Leaving releases them.
  scenePixel = 0; faceOverride = null;
  await advance(20000);
  identifyReply = {
    ok: true, code: "pending", pending: true, confirm_token: "tok-C",
    confirm_seconds: 3, direction: "out",
    employee: { id: 601, name: "Cai Jones", first_name: "Cai" },
  };
  scenePixel = 205;
  await advanceUntil("Cai countdown", () => action().includes("Clocking OUT"), 12000);
  const beforeCai = commits();
  const countdownsBefore = calls.filter((c) => c.url.includes("identify")).length;
  els["cancel-btn"].click();
  await advance(20000);                       // Cai stays in front of the camera
  check("A CANCELLED PERSON WHO STAYS IS NOT COUNTED DOWN AGAIN",
        commits() === beforeCai && !action().includes("Clocking OUT"),
        `commits=${commits()} action="${action()}"`);
  check("the kiosk kept looking while they stood there",
        calls.filter((c) => c.url.includes("identify")).length > countdownsBefore);

  scenePixel = 0;                             // Cai steps away...
  await advance(4000);
  scenePixel = 205;                           // ...and comes back
  const caiAgain = await advanceUntil(
    "Cai again", () => action().includes("Clocking OUT"), 12000);
  check("after stepping away, the countdown is offered again", caiAgain,
        `action="${action()}"`);

  const failed = results.filter((r) => !r.ok);
  console.log(`\n${results.length - failed.length}/${results.length} checks passed`);
  if (failed.length) console.log("failed: " + failed.map((f) => f.label).join("; "));
  process.exit(failed.length ? 1 : 0);
})();
