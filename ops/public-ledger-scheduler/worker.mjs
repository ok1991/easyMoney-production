const dispatchUrl = "https://api.github.com/repos/ok1991/easyMoney-production/actions/workflows/public-ledger.yml/dispatches";

export default {
  async scheduled(_controller, env) {
    const token = env.GITHUB_ACTIONS_TOKEN;
    if (!token) {
      throw new Error("Missing GITHUB_ACTIONS_TOKEN Worker secret");
    }

    const response = await fetch(dispatchUrl, {
      method: "POST",
      redirect: "error",
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${token}`,
        "Content-Type": "application/json",
        "User-Agent": "easymoney-public-ledger-scheduler",
        "X-GitHub-Api-Version": "2022-11-28"
      },
      body: JSON.stringify({ ref: "main" })
    });

    if (!response.ok) {
      throw new Error(`GitHub workflow dispatch failed (HTTP ${response.status})`);
    }
  }
};
