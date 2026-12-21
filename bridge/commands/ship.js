const actions = new Set(["preview", "status", "resume", "cancel", "accept"]);

export default {
  name: "ship",
  description: "Preview and ship the latest verified Forge change",
  label: "Forge /ship",
  request(text) {
    const [command = "preview", first, second, ...extra] = text.trim().match(/\S+/g) ?? [];
    if (!actions.has(command) || extra.length || (command !== "accept" && second)) {
      throw new Error("Use /ship, /ship status, /ship resume, /ship cancel, or /ship accept <head>.");
    }
    return {
      action: `ship-${command}`,
      run_id: command === "accept" ? second : first,
      head: command === "accept" ? first : undefined,
    };
  },
  format(response) {
    return [`${response.status}.`, response.detail, response.pr_url,
      response.head && `PR head ${response.head}`].filter(Boolean).join("\n");
  },
};
