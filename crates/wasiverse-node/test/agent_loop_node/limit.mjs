done = await takeTurn();
console.log(messages.at(-1).content);
console.log("exit code:", done.exitCode);
console.log("session ended:", session.endedReason);
