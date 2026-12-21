export default {
  name: "forge",
  description: "Run Forge, check status, or cancel",
  label: "Forge",
  request(text) {
    const goal = text.trim();
    const action = goal === "status" || goal === "cancel" ? goal : "run";
    return { action, goal };
  },
  format(response) {
    return JSON.stringify(response);
  },
};
