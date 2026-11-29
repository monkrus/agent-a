import { SETTINGS, VIDEO, Settings } from "./settings";

const F = (sec: number) => Math.round(sec * VIDEO.fps);

/* Scene timing in frames (30 fps). Change seconds here, not in the scenes.
   After changing anything here, run `npm run music` so the soundtrack follows. */
export const T = {
  typeStart: F(0.2),
  typeEnd: F(2.5),

  // "Your store": the agent finds nothing
  agentIn: F(3.0),
  cardsIn: F(3.2),
  enterStore: F(3.5),
  enterMove: F(0.5),
  firstCheck: F(4.1),
  checkGap: F(0.42),
  turn: F(5.35),

  // "Another store": the agent finds descriptions and buys (about 5 s)
  toCompetitor: F(5.55),
  competitorMove: F(0.5),
  compFirstCheck: F(6.5),
  compCheckGap: F(0.7),
  purchase: F(8.7),
  competitorSale: F(9.3), // that store's sales counter 0 -> 1

  imagineIn: F(10.5),
  imagineOut: F(12.5),

  daysStart: F(12.5),
  daysEnd: F(22.8), // last day lands here; the final number holds until outroIn
  firstDayFrames: 30, // about 1 s for day 1, then faster
  minDayFrames: 4,

  outroIn: F(23.5),
  totalIn: F(24.0),
  lineIn: F(24.8),
  brandIn: F(25.7),
  qrIn: F(26.2),
  end: F(VIDEO.seconds),
} as const;

/* Day durations shrink geometrically (day 1 ~1 s) and are solved so all
   days fit exactly between daysStart and daysEnd. */
export function daySchedule(days: number) {
  const total = T.daysEnd - T.daysStart;
  const durations = (r: number) =>
    Array.from({ length: days }, (_, i) => Math.max(T.minDayFrames, T.firstDayFrames * Math.pow(r, i)));
  const sum = (r: number) => durations(r).reduce((a, b) => a + b, 0);
  let lo = 0.3, hi = 1.0;
  if (sum(hi) <= total) lo = hi; // few days: just use constant length
  for (let k = 0; k < 60 && hi - lo > 1e-9; k++) {
    const mid = (lo + hi) / 2;
    if (sum(mid) > total) hi = mid; else lo = mid;
  }
  const d = durations(lo);
  const scale = total / d.reduce((a, b) => a + b, 0);
  const starts: number[] = [];
  let acc = 0;
  for (let i = 0; i < days; i++) { starts.push(T.daysStart + Math.round(acc)); acc += d[i] * scale; }
  const ends = starts.map((s, i) => (i + 1 < days ? starts[i + 1] : T.daysEnd));
  return starts.map((start, i) => ({ day: i + 1, start, end: ends[i], frames: ends[i] - start }));
}

/* Within one day: arrive -> find nothing -> leave; money counts up. */
export const DAY_PHASE = { arriveEnd: 0.32, crossAt: 0.38, leaveFrom: 0.62, countFrom: 0.42, countTo: 0.9 };

export type Marker = { time: number; frame: number; kind: string; cue: string; index?: number };

/* Sound-accent markers. `kind` is what scripts/make_music.py keys on. */
export function markers(s: Settings = SETTINGS): Marker[] {
  const sec = (f: number) => +(f / VIDEO.fps).toFixed(3);
  const list: Marker[] = [];
  const add = (frame: number, kind: string, cue: string, index?: number) =>
    list.push({ time: sec(frame), frame, kind, cue, ...(index !== undefined ? { index } : {}) });
  add(T.typeStart, "type_start", "typing starts");
  add(T.typeEnd, "type_end", "typing ends");
  add(T.agentIn, "agent_in", "agent appears");
  add(T.enterStore, "enter", "agent enters your store");
  s.checks.forEach((c, i) => add(T.firstCheck + i * T.checkGap, "red", `red cross ${i + 1}: ${c.label}`, i));
  add(T.turn, "turn", "agent turns around");
  add(T.toCompetitor, "move", "agent moves to the other store");
  s.competitorChecks.forEach((c, i) => add(T.compFirstCheck + i * T.compCheckGap, "green", `green check ${i + 1}: ${c.label}`, i));
  add(T.purchase, "purchase", "purchase at the other store");
  add(T.competitorSale, "sale", "other store's sales counter 0 -> 1");
  add(T.imagineIn, "imagine", "big 'Imagine' line");
  add(T.daysStart, "days_start", "day counter starts");
  daySchedule(s.days).forEach(d =>
    add(d.start + Math.round(d.frames * DAY_PHASE.countFrom), "day", `day ${d.day}: counter adds a lost sale`, d.day));
  add(T.daysEnd, "stop", `counter stops on day ${s.days}`);
  add(T.outroIn, "fade", "fade to dark");
  add(T.totalIn, "total", "total appears");
  add(T.brandIn, "brand", "brand appears");
  add(T.qrIn, "qr", "QR code appears");
  add(T.end, "end", "end of video");
  return list;
}
