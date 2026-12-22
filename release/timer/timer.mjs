// Starts the job that looks for a new Wasmtime. GitHub starts a schedule of its own hours late.
const JOB =
  "https://api.github.com/repos/ClayGendron/wasiverse/actions/workflows/wasmtime.yml/dispatches";

export default {
  async scheduled(_controller, env) {
    const answer = await fetch(JOB, {
      method: "POST",
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${env.GITHUB_TOKEN}`,
        "User-Agent": "wasiverse-wasmtime-timer",
        "X-GitHub-Api-Version": "2026-03-10",
      },
      body: JSON.stringify({ ref: "dev" }),
    });
    // Cloudflare marks the firing as failed and keeps the message in the Worker's logs.
    if (!answer.ok) throw new Error(`GitHub answered ${answer.status} and started no job`);
  },
};
