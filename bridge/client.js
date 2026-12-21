import { createConnection } from "node:net";

export function send(path, request) {
  return new Promise((resolve, reject) => {
    const socket = createConnection({ path });
    let response = "";
    socket.setEncoding("utf8");
    socket.setTimeout(15000, () => socket.destroy(new Error("Forge service timed out.")));
    socket.once("error", reject);
    socket.once("connect", () => socket.write(JSON.stringify(request) + "\n"));
    socket.on("data", (chunk) => {
      response += chunk;
      if (response.length > 32768) {
        socket.destroy(new Error("Forge returned an oversized response."));
      }
    });
    socket.once("end", () => {
      try {
        resolve(JSON.parse(response));
      } catch (error) {
        reject(error);
      }
    });
  });
}
