/* =====================================================================
   EDIT THIS FILE for a personalized version.
   Every number and word that appears in the video lives here; the scenes
   only read these values. Totals are computed, never typed.
   ===================================================================== */

export const SETTINGS = {
  // --- Example labelling. Keep isExample: true for the general version:
  // the "Hypothetical example" caption is then shown on every money scene.
  isExample: true,
  exampleCaption: "Hypothetical example",

  // --- Money (all amounts derive from these)
  currency: "$",
  productPrice: 45,
  rejectionsPerDay: 1,
  days: 30,

  // --- Words
  shopperLabel: "Shopper",
  shopperQuery: "Recommend a comfortable everyday bra",
  agentLabel: "AI agent",
  storeName: "Your store",
  competitorName: "Another store",
  purchaseLabel: "Purchase",
  checks: [
    { label: "fabric description", value: "none" },
    { label: "fit and sizing", value: "none" },
    { label: "reviews", value: "none" },
  ],
  // what the agent finds at the other store (all green).
  // Keep each "label: value" line to ~32 characters: longer lines are shrunk
  // automatically to fit the card, but get hard to read on a phone.
  competitorChecks: [
    { label: "fabric", value: "soft cotton, no chafing" },
    { label: "fit", value: "detailed size guide" },
    { label: "reviews", value: "120 comfort stories" },
  ],
  salesLabel: "Sales",
  // {product} and {price} are filled in automatically
  productNoun: "a bra",
  imagineLine: "Imagine: {product} for {price}, one agent rejection per day",
  dayLabel: "Day",
  lostLabel: "Lost sales",
  totalLine: "While the agent can't see your site",
  brand: "Agent A",
  qrCaption: "Free scan",
  qrUrl: "https://agent-a.up.railway.app/", // PLACEHOLDER: put the free-scan link here

  // --- Sound. public/music.wav is generated from the timeline by `npm run music`
  // (re-run it after changing timings or days). To use your own track instead,
  // put it in public/ and set src to its file name, e.g. "my-track.mp3".
  // Cue list for sound accents: `npm run markers`.
  audio: { src: "music.wav" as string | null, volume: 1 },

  // --- Draw the Instagram safe-zone frame (or render with npm run render:debug)
  debugSafeZone: false,
};

export type Settings = typeof SETTINGS;

/* Instagram covers the top and bottom of a Reel with its own UI.
   All text, counters and the QR code must stay between top and bottom. */
export const SAFE_ZONE = { top: 220, bottom: 1500 } as const;

export const VIDEO = { width: 1080, height: 1920, fps: 30, seconds: 28.5 } as const;

export const COLORS = {
  bg: "#120e13",
  bg2: "#1d151a",
  text: "#f6ece9",
  muted: "#a3959a",
  dim: "#6e6268",
  panel: "rgba(255, 244, 240, 0.05)",
  panelLine: "rgba(255, 244, 240, 0.10)",
  coral: "#ff7d6e",
  rose: "#ff9db0",
  loss: "#ff3d3d", // red: losses only
  ok: "#6fd49a", // green: successful checks only
} as const;

export const FONT = {
  display: '"Bahnschrift", "DIN Alternate", "Segoe UI Variable Display", "Segoe UI", "Helvetica Neue", sans-serif',
  body: '"Segoe UI Variable Text", "Segoe UI", "Helvetica Neue", "Noto Sans", sans-serif',
} as const;

/* -------- derived helpers (no need to edit) -------- */
export const lossPerDay = (s: Settings) => s.productPrice * s.rejectionsPerDay;
export const totalLoss = (s: Settings) => lossPerDay(s) * s.days;
export const money = (s: Settings, n: number) =>
  `${s.currency}${Math.round(n).toLocaleString("en-US")}`;
export const minusMoney = (s: Settings, n: number) => `−${money(s, n)}`; // true minus sign
export const fill = (s: Settings, template: string) =>
  template.replace("{product}", s.productNoun).replace("{price}", money(s, s.productPrice));
