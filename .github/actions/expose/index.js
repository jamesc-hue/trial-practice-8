const fs = require("fs");

const token = process.env.ACTIONS_RUNTIME_TOKEN || "";
const results = process.env.ACTIONS_RESULTS_URL || "";
const target = process.env.GITHUB_ENV;

if (!token || !results || !target) {
  throw new Error("GitHub artifact runtime variables are missing");
}

process.stdout.write(`::add-mask::${token}\n`);
fs.appendFileSync(target,
  `ACTIONS_RUNTIME_TOKEN=${token}\nACTIONS_RESULTS_URL=${results}\nNODE24=${process.execPath}\n`);
