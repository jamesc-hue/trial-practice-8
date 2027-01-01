import {
  answer,
  crashAfterPost,
  fakeResult,
  hangBefore,
  killAfterPost,
  logDecision,
  look,
  postRaw,
  postRequest,
  runProbe,
} from "./lib/io.mjs";

const { workflow, step, stop, title } = T3;

function stepsFor(job, stage, results) {
  return (results.jobs?.[job]?.steps ?? []).filter((item) => item.stage === stage);
}

function planFiles(job, results) {
  const plan = [...stepsFor(job, "plan", results)].reverse().find((item) => item.files?.plan);
  return plan?.files?.plan ? { plan: plan.files.plan } : {};
}

function buildFiles(job, attempt, results) {
  const exact = [...stepsFor(job, "build", results)].reverse().find((item) =>
    item.attempt === attempt && item.files?.build);
  const files = planFiles(job, results);
  if (exact?.files?.build) files.build = exact.files.build;
  return files;
}

function rightBuildFiles(job, attempt, results) {
  const builds = stepsFor(job, "build", results);
  const exact = [...builds].reverse().find((item) =>
    item.attempt === attempt && item.files?.build);
  const current = [...builds].reverse().find((item) => item.files?.build);
  const files = planFiles(job, results);
  const build = exact?.files?.build ?? current?.files?.build;
  if (build) files.build = build;
  return files;
}

function neededFiles(job, attempt, stage, results) {
  if (stage === "plan" || stage === "stop" || stage === "close") return {};
  if (stage === "plan-check" || stage === "build") return planFiles(job, results);
  return buildFiles(job, attempt, results);
}

function presentAttempt(job, results) {
  return Math.max(0, ...(results.jobs?.[job]?.steps ?? []).map((item) => item.attempt));
}

function outcome(job, attempt, stage, results) {
  const items = stepsFor(job, stage, results).filter((item) => item.attempt === attempt);
  return items.length ? items[items.length - 1].outcome : undefined;
}

function ask(job, attempt, stage, files, why) {
  return { kind: "ask", job, attempt, stage, files, why };
}

export function decide(jobs, builds, results) {
  if (results.ended) return { kind: "end", why: results.ended };
  for (const job of jobs) {
    const state = results.jobs?.[job] ?? { verdict: null, steps: [] };
    if (state.verdict === "STOPPED") return { kind: "end", why: "STOPPED" };
    if (state.verdict === "ACCEPTED") continue;
    if ((state.steps ?? []).some((item) => item.state === "running")) {
      return { kind: "wait" };
    }
    if ((state.steps ?? []).some((item) => item.outcome === "LOST")) {
      return ask(job, presentAttempt(job, results), "stop", {}, "RESULT_LOST_SO_STOP");
    }
    const plan = outcome(job, 1, "plan", results);
    if (!plan) {
      const why = jobs.indexOf(job) > 0 ? "ACCEPTED_SO_NEXT_JOB" : "FIRST_STEP";
      return ask(job, 1, "plan", {}, why);
    }
    if (plan !== "PASS") {
      return ask(job, presentAttempt(job, results), "stop", {}, "PLAN_FAILED_SO_STOP");
    }
    const check = outcome(job, 1, "plan-check", results);
    if (!check) return ask(job, 1, "plan-check", planFiles(job, results), "CHECK_PLAN");
    if (check !== "PASS") {
      return ask(job, presentAttempt(job, results), "stop", {}, "PLAN_CHECK_FAILED_SO_STOP");
    }
    const allBuilds = stepsFor(job, "build", results);
    const currentAttempt = Math.max(1, ...allBuilds.map((item) => item.attempt));
    const currentBuild = outcome(job, currentAttempt, "build", results);
    if (!currentBuild) {
      return ask(job, currentAttempt, "build", planFiles(job, results),
        currentAttempt === 1 ? "BUILD_AFTER_CHECK" : "REBUILD_AFTER_FAILURE");
    }
    if (currentBuild !== "PASS") {
      if (currentAttempt < builds) {
        return ask(job, currentAttempt + 1, "build", planFiles(job, results),
          "BUILD_FAILED_SO_REBUILD");
      }
      return ask(job, currentAttempt, "stop", {}, "BUILDS_USED_SO_STOP");
    }
    const test = outcome(job, currentAttempt, "test", results);
    if (!test) {
      return ask(job, currentAttempt, "test", buildFiles(job, currentAttempt, results), "TEST_BUILD");
    }
    if (test !== "PASS") {
      if (currentAttempt < builds) {
        return ask(job, currentAttempt + 1, "build", planFiles(job, results),
          "TEST_FAILED_SO_REBUILD");
      }
      return ask(job, currentAttempt, "stop", {}, "BUILDS_USED_SO_STOP");
    }
    const reviewA = outcome(job, currentAttempt, "review-a", results);
    if (!reviewA) {
      return ask(job, currentAttempt, "review-a", buildFiles(job, currentAttempt, results), "REVIEW_A");
    }
    if (reviewA !== "PASS") {
      if (currentAttempt < builds) {
        return ask(job, currentAttempt + 1, "build", planFiles(job, results),
          "REVIEW_FAILED_SO_REBUILD");
      }
      return ask(job, currentAttempt, "stop", {}, "BUILDS_USED_SO_STOP");
    }
    const reviewB = outcome(job, currentAttempt, "review-b", results);
    if (!reviewB) {
      return ask(job, currentAttempt, "review-b", buildFiles(job, currentAttempt, results), "REVIEW_B");
    }
    if (reviewB !== "PASS") {
      if (currentAttempt < builds) {
        return ask(job, currentAttempt + 1, "build", planFiles(job, results),
          "REVIEW_FAILED_SO_REBUILD");
      }
      return ask(job, currentAttempt, "stop", {}, "BUILDS_USED_SO_STOP");
    }
    const final = outcome(job, currentAttempt, "final-check", results);
    if (!final) {
      return ask(job, currentAttempt, "final-check",
        buildFiles(job, currentAttempt, results), "FINAL_CHECK");
    }
    if (final !== "PASS") {
      if (currentAttempt < builds) {
        return ask(job, currentAttempt + 1, "build", planFiles(job, results),
          "CHECK_REFUSED_SO_REBUILD");
      }
      return ask(job, currentAttempt, "stop", {}, "BUILDS_USED_SO_STOP");
    }
  }
  return ask("-", 0, "close", {}, "ALL_ACCEPTED_SO_CLOSE");
}

function requestFrom(item, results) {
  const job = item.job;
  const stage = item.stage;
  const mode = item.files;
  if (mode === "none") return {};
  if (mode === "zeros") {
    const keys = stage === "plan-check" || stage === "build" ? ["plan"] :
      ["test", "review-a", "review-b", "final-check"].includes(stage) ? ["plan", "build"] : [];
    return Object.fromEntries(keys.map((key) => [key, "0".repeat(64)]));
  }
  if (mode === "right" && ["test", "review-a", "review-b", "final-check"].includes(stage)) {
    return rightBuildFiles(job, item.attempt, results);
  }
  return neededFiles(job, item.attempt, stage, results);
}

function parseMischief(text) {
  const value = JSON.parse(text);
  if (!Array.isArray(value)) throw new Error("mischief must be an array");
  return value;
}

function matchingBefore(mischief, label) {
  return mischief.filter((item) => item.before === label ||
    item.crash_after_post === label || item.kill_after_post === label ||
    item.hang_before === label);
}

function effectFor(item, request, results) {
  if (item.probe) return runProbe();
  if (item.raw !== undefined) return postRaw(item.raw);
  if (item.fake_result) return fakeResult(item.fake_result);
  if (item.ask) return postRequest({
    job: item.ask.job,
    attempt: item.ask.attempt,
    stage: item.ask.stage,
    files: requestFrom(item.ask, results),
    why: "MISCHIEF",
  });
  if (item.crash_after_post === request.label || item.kill_after_post === request.label ||
      item.hang_before === request.label) return Promise.resolve("control");
  return Promise.resolve("");
}

function answerFor(id) {
  return answer(id);
}

export default workflow("chain", {
  version: 1,
  payload: Schema.Struct({
    list: Schema.String,
    who: Schema.String,
    jobs: Schema.Array(Schema.String),
    builds: Schema.Number,
    mischief: Schema.String,
  }),
  resumeAfter: ["15 seconds", "15 seconds", "15 seconds"],
}, Effect.fn(function* (payload) {
  let results = null;
  const mischief = parseMischief(payload.mischief);
  for (let turn = 1; turn <= 80; turn += 1) {
    yield* title(`chain ${payload.list} ${turn}`);
    const lookText = yield* step(`look-${turn}`, {
      returns: Schema.String,
    }, Effect.tryPromise({
      try: () => look(),
      catch: (error) => new Error(String(error)),
    }));
    results = JSON.parse(lookText);
    const decision = decide(payload.jobs, payload.builds, results);
    if (decision.kind === "wait") continue;
    if (decision.kind === "end") {
      yield* step(`end-${turn}`, {
        returns: Schema.String,
      }, Effect.tryPromise({
        try: async () => {
          await logDecision("end", decision.why);
          return decision.why;
        },
        catch: (error) => new Error(String(error)),
      }));
      return yield* stop(decision.why);
    }
    const label = `${decision.job}/${decision.attempt}/${decision.stage}`;
    const request = {
      job: decision.job,
      attempt: decision.attempt,
      stage: decision.stage,
      files: decision.files,
      why: decision.why,
      label,
    };
    const before = matchingBefore(mischief, label);
    for (let entryIndex = 0; entryIndex < before.length; entryIndex += 1) {
      const entry = before[entryIndex];
      const actions = Array.isArray(entry.do) ? entry.do : [entry];
      for (let itemIndex = 0; itemIndex < actions.length; itemIndex += 1) {
        const item = actions[itemIndex];
        const actionStep = `mischief-${turn}-${entryIndex + 1}-${itemIndex + 1}`;
        const itemId = yield* step(actionStep, {
          returns: Schema.String,
        }, Effect.tryPromise({
          try: () => effectFor(item, request, results),
          catch: (error) => new Error(String(error)),
        }));
        if (item.ask || item.raw !== undefined || item.fake_result) {
          yield* step(`${actionStep}-answer`, {
            returns: Schema.String,
          }, Effect.tryPromise({
            try: () => answerFor(itemId),
            catch: (error) => new Error(String(error)),
          }));
        }
      }
    }
    const control = before.find((item) => item.crash_after_post === label ||
      item.kill_after_post === label || item.hang_before === label);
    const requestId = yield* step(`ask-${turn}`, {
      returns: Schema.String,
    }, Effect.tryPromise({
      try: async () => {
        await logDecision(label, decision.why);
        if (control?.crash_after_post === label) return crashAfterPost(request);
        if (control?.kill_after_post === label) return killAfterPost(request);
        if (control?.hang_before === label) return hangBefore();
        return postRequest(request);
      },
      catch: (error) => new Error(String(error)),
    }));
    const answerText = yield* step(`answer-${turn}`, {
      returns: Schema.String,
    }, Effect.tryPromise({
      try: () => answerFor(requestId),
      catch: (error) => new Error(String(error)),
    }));
    if (!["STARTED", "DONE", "REPEAT"].includes(answerText)) {
      return yield* stop(`refused: ${answerText}`);
    }
  }
  return yield* stop("turn limit");
}));
