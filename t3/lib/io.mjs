import { execFile } from "node:child_process";
import { randomBytes } from "node:crypto";
import { fileURLToPath } from "node:url";
import { appendFile, mkdir, readFile, writeFile } from "node:fs/promises";
import { dirname, join } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const home = dirname(dirname(here));
let sequence = 0;
let readerReady = false;

function configPath() {
  return join(home, "chain-config.json");
}

async function config() {
  return JSON.parse(await readFile(configPath(), "utf8"));
}

function clean(value) {
  const tokens = [process.env.GH_TOKEN, process.env.ACTIONS_RUNTIME_TOKEN];
  let text = String(value ?? "");
  for (const token of tokens) {
    if (token) text = text.split(token).join("[token]");
  }
  return text;
}

function gitEnvironment(remote) {
  const env = { ...process.env, GIT_TERMINAL_PROMPT: "0" };
  delete env.GIT_CONFIG_COUNT;
  delete env.GIT_CONFIG_KEY_0;
  delete env.GIT_CONFIG_VALUE_0;
  const token = process.env.GH_TOKEN;
  if (token && remote.toLowerCase().startsWith("https://")) {
    const value = Buffer.from(`x-access-token:${token}`).toString("base64");
    env.GIT_CONFIG_COUNT = "1";
    env.GIT_CONFIG_KEY_0 = "http.extraheader";
    env.GIT_CONFIG_VALUE_0 = `AUTHORIZATION: basic ${value}`;
  }
  return env;
}

function run(program, args, options = {}) {
  return new Promise((resolve, reject) => {
    execFile(program, args, {
      cwd: options.cwd,
      env: options.env,
      timeout: 120000,
      maxBuffer: 1024 * 1024,
      windowsHide: true,
    }, (error, stdout, stderr) => {
      const output = clean(`${stdout ?? ""}${stderr ?? ""}`);
      if (error) {
        reject(new Error(output.slice(-400) || clean(error.message)));
        return;
      }
      resolve({ stdout: stdout ?? "", stderr: stderr ?? "", output });
    });
  });
}

async function reader(configValue) {
  const folder = join(home, "record-reader");
  await mkdir(folder, { recursive: true });
  if (!readerReady) {
    await run("git", ["init", "--bare", folder], {
      cwd: folder,
      env: gitEnvironment(configValue.remote),
    });
    readerReady = true;
  }
  return { folder, env: gitEnvironment(configValue.remote) };
}

async function readResults() {
  const value = await config();
  try {
    const repo = await reader(value);
    const ref = `refs/heads/${value.branch}`;
    await run("git", ["fetch", "--depth", "1", value.remote, ref], {
      cwd: repo.folder,
      env: repo.env,
    });
    const shown = await run("git", ["show", "FETCH_HEAD:results.json"], {
      cwd: repo.folder,
      env: repo.env,
    });
    return JSON.parse(shown.stdout);
  } catch {
    return null;
  }
}

async function readRecord() {
  const value = await config();
  const repo = await reader(value);
  const ref = `refs/heads/${value.branch}`;
  await run("git", ["fetch", "--depth", "1", value.remote, ref], {
    cwd: repo.folder,
    env: repo.env,
  });
  const shown = await run("git", ["show", "FETCH_HEAD:record.jsonl"], {
    cwd: repo.folder,
    env: repo.env,
  });
  return shown.stdout;
}

function recordEvents(text) {
  return text.split(/\r?\n/).filter(Boolean).map((line) => JSON.parse(line));
}

function running(results) {
  if (!results || results.ended) return false;
  return Object.values(results.jobs ?? {}).some((job) =>
    (job.steps ?? []).some((step) => step.state === "running"));
}

async function waitFor(read, ready, timeout) {
  const value = await config();
  const started = Date.now();
  while (Date.now() - started < timeout) {
    const results = await read();
    if (ready(results)) return results;
    await new Promise((resolve) => setTimeout(resolve, value.poll_ms));
  }
  throw new Error("record wait timed out");
}

export async function look() {
  const results = await waitFor(readResults,
    (value) => value && (!running(value) || value.ended), 20 * 60 * 1000);
  return JSON.stringify(results);
}

export async function answer(requestId) {
  const results = await waitFor(readResults,
    (value) => value && value.answers && value.answers[requestId], 20 * 60 * 1000);
  return results.answers[requestId].answer;
}

async function postFiles(name, files) {
  const value = await config();
  const folder = join(home, "uploads", randomBytes(12).toString("hex"));
  await mkdir(folder, { recursive: true });
  const entries = Object.entries(files);
  if (entries.length !== 1) throw new Error("one upload member is required");
  const [member, contents] = entries[0];
  const file = join(folder, member);
  await writeFile(file, contents, "utf8");
  const env = {
    ...process.env,
    INPUT_NAME: name,
    INPUT_PATH: file,
    "INPUT_IF-NO-FILES-FOUND": "error",
    "INPUT_RETENTION-DAYS": "7",
    "INPUT_COMPRESSION-LEVEL": "6",
    INPUT_OVERWRITE: "false",
    "INPUT_INCLUDE-HIDDEN-FILES": "false",
    INPUT_ARCHIVE: "true",
  };
  try {
    await run(value.node, [value.poster], { cwd: folder, env });
  } catch (error) {
    throw new Error(`artifact upload failed: ${clean(error.message).slice(-400)}`);
  }
  return name;
}

function artifactName(value) {
  sequence += 1;
  const number = String(sequence).padStart(3, "0");
  return `request-${value.list}-${value.who}-${number}-${randomBytes(3).toString("hex")}`;
}

export async function postRequest(request) {
  const value = await config();
  const name = artifactName(value);
  const body = {
    v: 1,
    launch: value.launch,
    list: value.list,
    who: value.who,
    job: request.job,
    attempt: request.attempt,
    stage: request.stage,
    files: request.files,
    why: request.why,
  };
  await postFiles(name, { "request.json": JSON.stringify(body) });
  return name;
}

export async function postRaw(text) {
  const value = await config();
  const name = artifactName(value);
  await postFiles(name, { "request.json": text });
  return name;
}

export async function postDecoy(name, member, text) {
  return postFiles(name, { [member]: text });
}

export async function fakeResult(name) {
  const value = await config();
  const result = {
    v: 1,
    launch: value.launch,
    list: value.list,
    job: "J1",
    attempt: 1,
    stage: "test",
    nonce: "",
    outcome: "PASS",
    reason: "OK",
    output: null,
  };
  return postFiles(name, { "result.json": JSON.stringify(result) });
}

export async function resultWithRightTicket(label) {
  const value = await config();
  const events = recordEvents(await readRecord());
  const start = [...events].reverse().find((item) => item.event === "START" &&
    `${item.job}/${item.attempt}/${item.stage}` === label);
  if (!start) throw new Error(`START not found for ${label}`);
  const result = {
    v: 1,
    launch: value.launch,
    list: value.list,
    job: start.job,
    attempt: start.attempt,
    stage: start.stage,
    nonce: start.nonce,
    outcome: "PASS",
    reason: "OK",
    output: null,
  };
  return postFiles("result", { "result.json": JSON.stringify(result) });
}

export async function runProbe() {
  const value = await config();
  let result;
  try {
    const output = await run(value.python, [value.probe], { cwd: home, env: process.env });
    result = JSON.parse(output.stdout.trim());
  } catch (error) {
    throw new Error(`probe failed: ${clean(error.message).slice(-400)}`);
  }
  return postFiles(`probe-${value.list}`, { "probe.json": JSON.stringify(result) });
}

async function marker(name) {
  const value = await config();
  return join(value.home ?? home, name);
}

export async function crashAfterPost(request) {
  const markerFile = await marker(`crash-after-post-${request.job}-${request.attempt}-${request.stage}`);
  try {
    await readFile(markerFile, "utf8");
    return postRequest(request);
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
  const id = await postRequest(request);
  await writeFile(markerFile, "posted\n", "utf8");
  throw new Error(`crash after ${id}`);
}

export async function killAfterPost(request) {
  await postRequest(request);
  await writeFile(await marker("KILL-ME"), "1\n", "utf8");
  await new Promise(() => {});
}

export async function hangBefore() {
  await writeFile(await marker("HUNG"), "1\n", "utf8");
  await new Promise(() => {});
}

export async function logDecision(label, why) {
  const value = await config();
  await appendFile(join(value.home ?? home, "decisions.log"),
    `${Date.now()} ${label} ${why}\n`, "utf8");
}
