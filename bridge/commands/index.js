import { send } from "../client.js";
import forge from "./forge.js";
import ship from "./ship.js";

const commands = [forge, ship];

export function registerCommands(ctx, socketPath) {
  return ctx.command.transform((editor) => {
    for (const { name, description, label, request, format } of commands) {
      editor.add({
        name,
        description,
        async execute({ sessionID, prompt }) {
          let text;
          try {
            const response = await send(socketPath, { ...request(prompt.text), session: sessionID });
            if (response.error) throw new Error(response.error);
            text = format(response);
          } catch (error) {
            text = `BLOCKED. ${error.message}`;
          }
          await ctx.session.synthetic({ sessionID, text: `[${label}] ${text}`, resume: false });
        },
      });
    }
  });
}
