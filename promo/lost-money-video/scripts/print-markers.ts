/* Prints the sound-accent markers (seconds + frame + cue) and writes
   out/markers.json and out/markers.csv for whoever adds music/effects. */
import { mkdirSync, writeFileSync } from "node:fs";
import { markers } from "../src/timeline";
import { SETTINGS, VIDEO } from "../src/settings";

const list = markers();
mkdirSync("out", { recursive: true });
writeFileSync("out/markers.json", JSON.stringify({
  meta: { fps: VIDEO.fps, duration: VIDEO.seconds, queryLength: SETTINGS.shopperQuery.length, days: SETTINGS.days },
  markers: list,
}, null, 2));
writeFileSync("out/markers.csv", "time_s,frame,kind,cue\n" + list.map(m => `${m.time},${m.frame},${m.kind},"${m.cue}"`).join("\n") + "\n");
for (const m of list) console.log(`${m.time.toFixed(2).padStart(6)} s  frame ${String(m.frame).padStart(3)}  ${m.cue}`);
console.log(`\n${list.length} markers -> out/markers.json, out/markers.csv`);
