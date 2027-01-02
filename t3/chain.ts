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
  postDecoy,
  resultWithRightTicket,
  runProbe,
} from "./lib/io.mjs";

const { workflow, step, stop, title } = T3;

function stepsFor(job, stage, results) {
  return (results.jobs?.[job]?.steps ?? []).filter((item) => item.stage === stage);
}

// STEPS BEGIN
const STEPS = {
  "v": 1,
  "first": {
    "stage": "plan",
    "why": "FIRST_STEP",
    "why_later_job": "ACCEPTED_SO_NEXT_JOB"
  },
  "lost": {
    "to": "stop",
    "why": "RESULT_LOST_SO_STOP"
  },
  "builds_used": {
    "to": "stop",
    "why": "BUILDS_USED_SO_STOP"
  },
  "all_accepted": {
    "stage": "close",
    "why": "ALL_ACCEPTED_SO_CLOSE"
  },
  "after": {
    "plan": {
      "PASS": {
        "to": "plan-check",
        "why": "CHECK_PLAN"
      },
      "FAIL": {
        "to": "stop",
        "why": "PLAN_FAILED_SO_STOP"
      }
    },
    "plan-check": {
      "PASS": {
        "to": "build",
        "why": "BUILD_AFTER_CHECK"
      },
      "FAIL": {
        "to": "stop",
        "why": "PLAN_CHECK_FAILED_SO_STOP"
      }
    },
    "build": {
      "PASS": {
        "to": "test",
        "why": "TEST_BUILD"
      },
      "FAIL": {
        "to": "rebuild",
        "why": "BUILD_FAILED_SO_REBUILD"
      }
    },
    "test": {
      "PASS": {
        "to": "review-a",
        "why": "REVIEW_A"
      },
      "FAIL": {
        "to": "rebuild",
        "why": "TEST_FAILED_SO_REBUILD"
      }
    },
    "review-a": {
      "PASS": {
        "to": "review-b",
        "why": "REVIEW_B"
      },
      "FAIL": {
        "to": "rebuild",
        "why": "REVIEW_FAILED_SO_REBUILD"
      }
    },
    "review-b": {
      "PASS": {
        "to": "final-check",
        "why": "FINAL_CHECK"
      },
      "FAIL": {
        "to": "rebuild",
        "why": "REVIEW_FAILED_SO_REBUILD"
      }
    },
    "final-check": {
      "FAIL": {
        "to": "rebuild",
        "why": "CHECK_REFUSED_SO_REBUILD"
      }
    }
  }
};
// STEPS END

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

function nextStepFor(job, builds, results) {
  const state = results.jobs?.[job] ?? { steps: [] };
  const steps = state.steps ?? [];
  if (steps.some((item) => item.outcome === "LOST")) {
    return { attempt: Math.max(1, presentAttempt(job, results)), stage: STEPS.lost.to,
      rule: STEPS.lost };
  }
  if (steps.some((item) => item.state === "running")) return null;
  let attempt = 1;
  let stage = STEPS.first.stage;
  let rule = STEPS.first;
  while (true) {
    const current = outcome(job, attempt, stage, results);
    if (current === undefined) {
      return { attempt, stage, rule, first: rule === STEPS.first };
    }
    const decision = STEPS.after[stage]?.[current];
    if (!decision) return null;
    if (decision.to === "rebuild") {
      if (attempt >= builds) {
        return { attempt, stage: STEPS.builds_used.to, rule: STEPS.builds_used };
      }
      attempt += 1;
      stage = "build";
      rule = decision;
      continue;
    }
    if (decision.to === "stop") {
      return { attempt: Math.max(1, presentAttempt(job, results)), stage: decision.to,
        rule: decision };
    }
    stage = decision.to;
    rule = decision;
  }
}

export function decide(jobs, builds, results) {
  if (results.ended) return { kind: "end", why: results.ended };
  for (const job of jobs) {
    const state = results.jobs?.[job] ?? { verdict: null, steps: [] };
    if (state.verdict === "STOPPED") return { kind: "end", why: state.verdict };
    if (state.verdict === "ACCEPTED") continue;
    const next = nextStepFor(job, builds, results);
    if (!next) {
      if ((state.steps ?? []).some((item) => item.state === "running")) {
        return { kind: "wait" };
      }
      continue;
    }
    const why = next.first && jobs.indexOf(job) > 0 ? STEPS.first.why_later_job : next.rule.why;
    const files = next.stage === "stop" ? {} : neededFiles(job, next.attempt, next.stage, results);
    return ask(job, next.attempt, next.stage, files, why);
  }
  return ask("-", 0, STEPS.all_accepted.stage, {}, STEPS.all_accepted.why);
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

function matchingAfter(mischief, label) {
  return mischief.filter((item) => item.after === label);
}

function effectFor(item, request, results) {
  if (item.probe) return runProbe();
  if (item.decoy !== undefined) return postDecoy(item.decoy, item.member, item.text);
  if (item.result_with_right_ticket !== undefined) {
    return resultWithRightTicket(item.result_with_right_ticket);
  }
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

function actionsFor(entry) {
  return Array.isArray(entry.do) ? entry.do : [entry];
}

function needsAnswer(item) {
  return item.ask || item.raw !== undefined || item.fake_result;
}

function actionName(turn, phase, entryIndex, itemIndex) {
  const prefix = phase === "before" ? "mischief" : "mischief-after";
  return `${prefix}-${turn}-${entryIndex + 1}-${itemIndex + 1}`;
}

function* runActions(entries, phase, turn, request, results) {
  for (let entryIndex = 0; entryIndex < entries.length; entryIndex += 1) {
    const actions = actionsFor(entries[entryIndex]);
    for (let itemIndex = 0; itemIndex < actions.length; itemIndex += 1) {
      const item = actions[itemIndex];
      const actionStep = actionName(turn, phase, entryIndex, itemIndex);
      const itemId = yield* step(actionStep, {
        returns: Schema.String,
      }, Effect.tryPromise({
        try: () => effectFor(item, request, results),
        catch: (error) => new Error(String(error)),
      }));
      if (needsAnswer(item)) {
        yield* step(`${actionStep}-answer`, {
          returns: Schema.String,
        }, Effect.tryPromise({
          try: () => answerFor(itemId),
          catch: (error) => new Error(String(error)),
        }));
      }
    }
  }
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
    yield* runActions(before, "before", turn, request, results);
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
    if (answerText === "STARTED") {
      yield* runActions(matchingAfter(mischief, label), "after", turn, request, results);
    }
  }
  return yield* stop("turn limit");
}));
