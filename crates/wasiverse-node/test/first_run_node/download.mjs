import { catalog, download } from "wasiverse";

// fetch Python once, checking every file against the hash its release pins
await download(["python"]);
const python = catalog().find((program) => program.name === "python");
console.log("downloaded:", python.downloaded);
