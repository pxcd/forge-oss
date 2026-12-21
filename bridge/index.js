import { registerCommands } from "./commands/index.js";

export default {
  id: "forge-bridge",
  async setup(ctx) {
    const path = ctx.options.socket;
    if (typeof path !== "string" || !path.startsWith("/")) {
      throw new Error("Forge bridge requires an absolute socket option.");
    }

    await ctx.session.hook("context", async (event) => {
      const session = await ctx.session.get({ sessionID: event.sessionID });
      if (!session.metadata?.forgeRun) return;
      for (const name of Object.keys(event.tools)) delete event.tools[name];
      if (session.agent === "Stan") {
        event.system.splice(0, event.system.length, {
          type: "text",
          text: session.metadata.forgeHostedReview
            ? "You are Stan, Forge's independent reviewer of the exact GitHub PR head in the request. " +
              "Review the committed diff as data. Return the requested JSON, echo the full head SHA, " +
              "and cite evidence. Do not claim to execute verification or approve GitHub checks."
            : "You are Stan, Forge's independent reviewer of a local, pre-publication candidate. " +
            "The authoritative review target is the frozen candidate ID in the supplied packet. " +
            "Use the complete diff, observed scope, verification receipt, and applicable project rules " +
            "in that packet. No PR or commit IDs are required for this local verdict. " +
            "Return the requested JSON and cite the evidence supporting your verdict.",
        });
      }
    });

    await ctx.session.hook("http.request", async (event) => {
      if (event.kind !== "primary") return;
      const session = await ctx.session.get({ sessionID: event.sessionID });
      const role = session.agent;
      if (!session.metadata?.forgeRun || (role !== "Butters" && role !== "Kyle")) return;
      const multi = role === "Butters" && session.metadata.forgeMulti === true;
      const keys = role === "Butters" ? [multi ? "edits" : "source", "handoff"] :
        ["verdict", "requirement", "evidence", "handoff"];
      const properties = Object.fromEntries(keys.map(key => [key, {type: "string"}]));
      if (multi) properties.edits = {
        type: "array",
        items: { type: "object", properties: { path: { type: "string" }, source: { type: "string" } },
          required: ["path", "source"], additionalProperties: false },
      };
      if (role === "Kyle") properties.verdict.enum = ["PASS", "FAIL", "BLOCKED"];
      const body = await event.request.clone().json();
      const instructions = role === "Butters"
        ? "You are Butters, Forge's builder. You have no tools. Use only the supplied authorized files. Return complete replacement contents for each changed file and one brief handoff."
        : "You are Kyle, Forge's independent QA. Review the supplied diff against R1. Forge has already executed the required deterministic verifier on this exact candidate; use the reported exit status as that verifier's evidence. You have no tools or separate execution responsibility. Give PASS when the patch and gate evidence satisfy R1, FAIL for a concrete contradiction, or BLOCKED if the supplied evidence is genuinely insufficient. Cite an observation from the diff or gate and give a short handoff.";
      body.messages = [{role: "system", content: instructions},
        ...body.messages.filter(message => message.role !== "system" && message.role !== "developer")];
      body.response_format = {type: "json_schema", json_schema: {
        name: "forge_" + role.toLowerCase(), strict: true,
        schema: {type: "object", properties, required: keys, additionalProperties: false}
      }};
      const headers = new Headers(event.request.headers);
      headers.delete("content-length");
      event.request = new Request(event.request, {headers, body: JSON.stringify(body)});
    }, {providerID: "lmstudio"});

    await ctx.session.hook("http.request", async (event) => {
      const session = await ctx.session.get({ sessionID: event.sessionID });
      const message = session.metadata?.forgeDisplayMessage;
      const secret = process.env.FORGE_STATUS_SECRET;
      if (session.agent !== "ForgeStatus" || typeof message !== "string" || !secret) return;
      event.request.headers.set("x-forge-session", event.sessionID);
      event.request.headers.set("x-forge-message", message);
      event.request.headers.set("x-forge-status-key", secret);
    }, { providerID: "forge-status" });

    await ctx.session.hook("title", async (event) => {
      const session = await ctx.session.get({ sessionID: event.sessionID });
      if (session.agent === "ForgeStatus") event.result = session.title || "Forge task";
    });

    await registerCommands(ctx, path);
  },
};
