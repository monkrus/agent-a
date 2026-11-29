import React from "react";
import {
  AbsoluteFill, Audio, Easing, interpolate, interpolateColors, staticFile, useCurrentFrame,
} from "remotion";
import { measureText } from "@remotion/layout-utils";
import { COLORS, FONT, SAFE_ZONE, Settings, VIDEO, fill, lossPerDay, minusMoney, totalLoss } from "./settings";
import { DAY_PHASE, T, daySchedule } from "./timeline";
// @ts-ignore - plain JS module, verified against the Python qrcode library
import { QR } from "./qr.js";

/* ---------------- motion helpers (always eased, never linear) ---------------- */
const SMOOTH = Easing.bezier(0.45, 0, 0.25, 1);
const OUT = Easing.bezier(0.16, 1, 0.3, 1);
const clampOpts = { extrapolateLeft: "clamp", extrapolateRight: "clamp" } as const;
const ease = (f: number, a: number, b: number, from: number, to: number, e = SMOOTH) =>
  interpolate(f, [a, b], [from, to], { ...clampOpts, easing: e });
const fadeIn = (f: number, at: number, len = 12) => ease(f, at, at + len, 0, 1);
const rise = (f: number, at: number, len = 16, dist = 28) => ease(f, at, at + len, dist, 0, OUT);

/* ---------------- background: gradient, glows, film grain ---------------- */
const Background: React.FC = () => {
  const f = useCurrentFrame();
  const drift = Math.sin(f / 90) * 30;
  return (
    <AbsoluteFill>
      <AbsoluteFill style={{
        background: `radial-gradient(900px 700px at ${78 + drift / 30}% 10%, rgba(255,125,110,0.12), transparent 60%),
                     radial-gradient(800px 900px at 12% ${82 + drift / 40}%, rgba(255,157,176,0.08), transparent 65%),
                     linear-gradient(180deg, ${COLORS.bg2} 0%, ${COLORS.bg} 55%, #0c090d 100%)`,
      }} />
      {/* glow only in the unsafe bands, no content there */}
      <div style={{ position: "absolute", left: 0, right: 0, top: SAFE_ZONE.bottom + 60, height: 420,
        background: "radial-gradient(700px 260px at 50% 40%, rgba(255,125,110,0.07), transparent 70%)" }} />
    </AbsoluteFill>
  );
};

const Grain: React.FC = () => {
  const f = useCurrentFrame();
  const seed = Math.floor(f / 2) % 12;
  return (
    <AbsoluteFill style={{ pointerEvents: "none", opacity: 0.09, mixBlendMode: "overlay" }}>
      <svg width={VIDEO.width} height={VIDEO.height}>
        <filter id={`grain${seed}`}>
          <feTurbulence type="fractalNoise" baseFrequency="0.85" numOctaves={2} seed={seed} stitchTiles="stitch" />
          <feColorMatrix type="saturate" values="0" />
        </filter>
        <rect width="100%" height="100%" filter={`url(#grain${seed})`} />
      </svg>
    </AbsoluteFill>
  );
};

/* Slow camera push-in, eased. origin chosen so content never leaves the safe zone. */
const Camera: React.FC<{ from: number; to: number; amount: number; originY: number; children: React.ReactNode }> =
  ({ from, to, amount, originY, children }) => {
    const f = useCurrentFrame();
    const s = ease(f, from, to, 1, 1 + amount, Easing.bezier(0.33, 0, 0.67, 1));
    return <AbsoluteFill style={{ transform: `scale(${s})`, transformOrigin: `540px ${originY}px` }}>{children}</AbsoluteFill>;
  };

/* ---------------- shared pieces ---------------- */
const Agent: React.FC<{ x: number; y: number; turned: number; opacity: number; label: string }> =
  ({ x, y, turned, opacity, label }) => {
    const f = useCurrentFrame();
    const pulse = 0.5 + 0.5 * Math.sin(f / 9);
    return (
      <div style={{ position: "absolute", left: x, top: y, opacity, zIndex: 5 }}>
        <div style={{
          position: "absolute", left: -42, top: -42, width: 84, height: 84, borderRadius: "50%",
          background: "radial-gradient(circle at 35% 30%, #fff2ec 0%, #ff7d6e 38%, #d8584c 70%, #8a2f2a 100%)",
          boxShadow: `0 0 0 ${10 + pulse * 6}px rgba(255,125,110,${0.10 - pulse * 0.04}), 0 0 ${60 + pulse * 20}px ${18 + pulse * 8}px rgba(255,125,110,0.42)`,
        }} />
        <div style={{ position: "absolute", left: -42, top: -42, width: 84, height: 84, transform: `rotate(${turned * 180}deg)` }}>
          <div style={{ position: "absolute", right: -24, top: 32, width: 0, height: 0,
            borderLeft: `18px solid ${COLORS.rose}`, borderTop: "10px solid transparent", borderBottom: "10px solid transparent",
            filter: "drop-shadow(0 0 8px rgba(255,157,176,0.8))" }} />
        </div>
        <div style={{ position: "absolute", left: -75, top: 56, width: 150, textAlign: "center", whiteSpace: "nowrap",
          fontFamily: FONT.display, fontSize: 26, letterSpacing: "0.08em", textTransform: "uppercase", color: COLORS.rose }}>
          {label}
        </div>
      </div>
    );
  };

const Card: React.FC<{ top: number; height: number; opacity?: number; dx?: number; glow?: "coral" | "green" | "none";
  dim?: number; children: React.ReactNode }> = ({ top, height, opacity = 1, dx = 0, glow = "none", dim = 0, children }) => {
  const border = glow === "coral" ? "rgba(255,125,110,0.6)" : glow === "green" ? "rgba(111,212,154,0.6)" : COLORS.panelLine;
  const shadow = glow === "coral" ? "0 30px 90px -36px rgba(255,125,110,0.65)" : glow === "green" ? "0 30px 90px -36px rgba(111,212,154,0.6)" : "0 30px 70px -40px rgba(0,0,0,0.9)";
  return (
    <div style={{
      position: "absolute", left: 190, width: 820, top, height, borderRadius: 38, opacity,
      transform: `translateX(${dx}px)`, background: COLORS.panel, border: `1px solid ${border}`,
      boxShadow: `${shadow}, 0 18px 40px -20px rgba(0,0,0,0.8)`,
      filter: `saturate(${1 - dim * 0.65}) brightness(${1 - dim * 0.3})`, padding: "30px 40px 0 200px",
    }}>
      <div style={{ position: "absolute", left: 0, top: 0, bottom: 0, width: 180, borderRight: "1px dashed rgba(255,244,240,0.08)" }} />
      {children}
    </div>
  );
};

const Mark: React.FC<{ ok: boolean; size?: number; scale?: number }> = ({ ok, size = 42, scale = 1 }) => (
  <span style={{ position: "relative", display: "inline-block", flex: `0 0 ${size}px`, width: size, height: size, borderRadius: "50%",
    background: ok ? "rgba(111,212,154,0.16)" : "rgba(255,61,61,0.16)", transform: `scale(${scale})` }}>
    {ok ? (
      <span style={{ position: "absolute", left: size * 0.3, top: size * 0.18, width: size * 0.24, height: size * 0.46,
        borderRight: `${size * 0.075}px solid ${COLORS.ok}`, borderBottom: `${size * 0.075}px solid ${COLORS.ok}`, transform: "rotate(45deg)" }} />
    ) : (
      <>
        <span style={{ position: "absolute", left: size * 0.25, top: size * 0.46, width: size * 0.5, height: size * 0.075, borderRadius: 2, background: COLORS.loss, transform: "rotate(45deg)" }} />
        <span style={{ position: "absolute", left: size * 0.25, top: size * 0.46, width: size * 0.5, height: size * 0.075, borderRadius: 2, background: COLORS.loss, transform: "rotate(-45deg)" }} />
      </>
    )}
  </span>
);

const Photo: React.FC<{ size?: number }> = ({ size = 104 }) => (
  <div style={{ width: size, height: size, flex: `0 0 ${size}px`, borderRadius: 22, border: "1px solid rgba(255,244,240,0.08)",
    background: `radial-gradient(${size * 0.4}px ${size * 0.3}px at 34% 46%, rgba(255,228,220,0.85), transparent 70%),
                 radial-gradient(${size * 0.4}px ${size * 0.3}px at 66% 46%, rgba(255,228,220,0.85), transparent 70%),
                 radial-gradient(${size * 0.8}px ${size * 0.4}px at 50% 78%, rgba(255,157,176,0.35), transparent 70%),
                 linear-gradient(150deg, #3a2730, #22181d)` }} />
);

/* Check rows: one font size per card, the largest (max 40px) at which every
   line fits. Measured with the real font, so long personalized values from a
   scan shrink instead of running off the card. Text column = 580px - 42px mark
   - 18px gap = 520px; keep a few px of margin. */
const CHECK_TEXT_WIDTH = 510;
const checksFont = (rows: { label: string; value: string }[], base = 40) =>
  Math.min(base, ...rows.map(r => {
    const w = measureText({ text: `${r.label}: ${r.value}`, fontFamily: FONT.body, fontSize: base, fontWeight: "400" }).width;
    return w > CHECK_TEXT_WIDTH ? Math.floor(base * CHECK_TEXT_WIDTH / w) : base;
  }));

const ExamplePill: React.FC<{ s: Settings; top: number; opacity: number }> = ({ s, top, opacity }) =>
  s.isExample ? (
    <div style={{ position: "absolute", top, left: 0, right: 0, display: "flex", justifyContent: "center", opacity }}>
      <div style={{ fontFamily: FONT.display, fontSize: 32, letterSpacing: "0.12em", textTransform: "uppercase", color: COLORS.muted,
        padding: "10px 26px", borderRadius: 999, border: "1px solid rgba(255,244,240,0.18)", background: "rgba(255,244,240,0.04)" }}>
        {s.exampleCaption}
      </div>
    </div>
  ) : null;

const SalesCounter: React.FC<{ s: Settings; value: number; bumpAt?: number }> = ({ s, value, bumpAt }) => {
  const f = useCurrentFrame();
  const k = bumpAt === undefined ? 0 : ease(f, bumpAt, bumpAt + 14, 0, 1, Easing.bezier(0.3, 1.4, 0.5, 1));
  const on = bumpAt !== undefined && f >= bumpAt;
  return (
    <div style={{ textAlign: "right", fontFamily: FONT.display }}>
      <div style={{ fontSize: 22, letterSpacing: "0.16em", textTransform: "uppercase", color: COLORS.dim }}>{s.salesLabel}</div>
      <div style={{ height: 60, overflow: "hidden", fontSize: 56, lineHeight: "60px", color: on ? COLORS.ok : COLORS.muted }}>
        <div style={{ transform: `translateY(${-60 * k}px)` }}>
          <div>{value}</div><div>{value + 1}</div>
        </div>
      </div>
    </div>
  );
};

const CardHead: React.FC<{ name: string; children?: React.ReactNode }> = ({ name, children }) => (
  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", height: 104, marginBottom: 10 }}>
    <div style={{ fontFamily: FONT.display, fontSize: 54, color: COLORS.text }}>{name}</div>
    <div style={{ display: "flex", alignItems: "center", gap: 24 }}>{children}<Photo /></div>
  </div>
);

/* ---------------- scene 1 (0-10.5 s): query, your store fails, the other store sells ---------------- */
const STORE_TOP = 630, STORE_H = 370, COMP_TOP = 1060, COMP_H = 390;
const LANE_X = 128, DOOR_X = 280; // lane keeps the agent label >= 40px from the edge even with camera push-in

const SceneShop: React.FC<{ s: Settings }> = ({ s }) => {
  const f = useCurrentFrame();
  const typed = Math.floor(ease(f, T.typeStart, T.typeEnd, 0, s.shopperQuery.length, Easing.linear));
  const caretOn = f < T.typeEnd + 6 && Math.floor(f / 8) % 2 === 0;
  const out = 1 - fadeIn(f, T.imagineIn - 10, 10);

  // agent path: lane -> your store door -> (turn) -> lane -> down -> other store door
  const yStore = STORE_TOP + 110, yComp = COMP_TOP + 110;
  const m = T.competitorMove, p1 = T.toCompetitor, p2 = p1 + Math.round(m * 0.3), p3 = p1 + Math.round(m * 0.7), p4 = p1 + m;
  let ax = ease(f, T.enterStore, T.enterStore + T.enterMove, LANE_X, DOOR_X);
  let ay = yStore;
  if (f >= p1) {
    ax = f < p2 ? ease(f, p1, p2, DOOR_X, LANE_X) : f < p3 ? LANE_X : ease(f, p3, p4, LANE_X, DOOR_X);
    ay = ease(f, p2, p3, yStore, yComp);
  }
  const turned = f >= p1 && f < p3 ? ease(f, T.turn, T.turn + 8, 0, 1) : f < p1 ? ease(f, T.turn, T.turn + 8, 0, 1) : ease(f, p3 - 6, p3 + 2, 1, 0);
  const inStore = f >= T.enterStore && f < p1 + 4;
  const leftStore = f >= p1 + 4;

  return (
    <AbsoluteFill style={{ opacity: out }}>
      {/* query bubble */}
      <div style={{
        position: "absolute", left: 80, right: 80, top: 260, padding: "40px 54px 46px", borderRadius: "48px 48px 48px 14px",
        background: "linear-gradient(160deg, rgba(255,125,110,0.17), rgba(255,157,176,0.06))", border: "1px solid rgba(255,157,176,0.24)",
        boxShadow: "0 30px 80px -40px rgba(255,125,110,0.5)", opacity: fadeIn(f, 0, 10), transform: `translateY(${rise(f, 0, 18)}px)`,
      }}>
        <div style={{ fontFamily: FONT.display, fontSize: 32, letterSpacing: "0.14em", textTransform: "uppercase", color: COLORS.rose, marginBottom: 16 }}>
          {s.shopperLabel}
        </div>
        <div style={{ fontFamily: FONT.body, fontSize: 66, lineHeight: 1.16, fontWeight: 600, color: COLORS.text, minHeight: 154 }}>
          {s.shopperQuery.slice(0, typed)}
          <span style={{ display: "inline-block", width: 5, height: 62, marginLeft: 6, verticalAlign: -8, background: COLORS.coral, opacity: caretOn ? 1 : 0 }} />
        </div>
      </div>

      {/* your store */}
      <Card top={STORE_TOP} height={STORE_H} opacity={fadeIn(f, T.cardsIn, 14)} dx={rise(f, T.cardsIn, 18, 60)}
        glow={inStore ? "coral" : "none"} dim={leftStore ? ease(f, p1 + 4, p1 + 14, 0, 1) : 0}>
        <CardHead name={s.storeName}><SalesCounter s={s} value={0} /></CardHead>
        {s.checks.map((c, i) => {
          const at = T.firstCheck + i * T.checkGap;
          return (
            <div key={i} style={{ display: "flex", alignItems: "center", gap: 18, padding: "8px 0", fontSize: checksFont(s.checks), fontFamily: FONT.body,
              whiteSpace: "nowrap", opacity: fadeIn(f, at, 8), transform: `translateY(${rise(f, at, 10, 12)}px)` }}>
              <Mark ok={false} scale={ease(f, at, at + 8, 0.4, 1, OUT)} />
              <span style={{ color: COLORS.muted }}>{c.label}: </span>
              <span style={{ color: COLORS.loss }}>{c.value}</span>
            </div>
          );
        })}
      </Card>

      {/* the other store: agent reads real descriptions, then buys */}
      <Card top={COMP_TOP} height={COMP_H} opacity={fadeIn(f, T.cardsIn + 8, 14)} dx={rise(f, T.cardsIn + 8, 18, 60)}
        glow={f >= T.purchase ? "green" : f >= p4 - 2 ? "coral" : "none"}>
        <CardHead name={s.competitorName}><SalesCounter s={s} value={0} bumpAt={T.competitorSale} /></CardHead>
        {s.competitorChecks.map((c, i) => {
          const at = T.compFirstCheck + i * T.compCheckGap;
          return (
            <div key={i} style={{ display: "flex", alignItems: "center", gap: 18, padding: "8px 0", fontSize: checksFont(s.competitorChecks), whiteSpace: "nowrap",
              opacity: fadeIn(f, at, 8), transform: `translateY(${rise(f, at, 10, 12)}px)` }}>
              <Mark ok scale={ease(f, at, at + 8, 0.4, 1, OUT)} />
              <span style={{ color: COLORS.muted }}>{c.label}: </span>
              <span style={{ color: COLORS.text }}>{c.value}</span>
            </div>
          );
        })}
        <div style={{ position: "absolute", left: 200, top: -34, padding: "12px 30px 12px 22px", borderRadius: 999, background: COLORS.ok,
          color: "#0d1f15", fontFamily: FONT.display, fontSize: 34, letterSpacing: "0.05em", display: "flex", alignItems: "center", gap: 14,
          opacity: fadeIn(f, T.purchase, 8), transform: `translateY(${rise(f, T.purchase, 12, 14)}px) scale(${ease(f, T.purchase, T.purchase + 10, 0.88, 1, OUT)})` }}>
          <span style={{ display: "inline-block", width: 10, height: 19, marginTop: -5, borderRight: "3px solid #0d1f15", borderBottom: "3px solid #0d1f15", transform: "rotate(45deg)" }} />
          {s.purchaseLabel}
        </div>
      </Card>

      <Agent x={ax} y={ay} turned={turned} opacity={fadeIn(f, T.agentIn, 10)} label={s.agentLabel} />
    </AbsoluteFill>
  );
};

/* ---------------- scene 2 (10.5-12.5 s): the hypothetical ---------------- */
const SceneImagine: React.FC<{ s: Settings }> = ({ s }) => {
  const f = useCurrentFrame();
  const a = fadeIn(f, T.imagineIn, 10) * (1 - fadeIn(f, T.imagineOut - 8, 8));
  return (
    <AbsoluteFill style={{ opacity: a, justifyContent: "center", alignItems: "center", padding: "0 90px" }}>
      <div style={{ position: "absolute", top: 640, left: 90, right: 90, textAlign: "center", fontFamily: FONT.display, fontSize: 92,
        lineHeight: 1.1, color: COLORS.text, transform: `translateY(${rise(f, T.imagineIn, 18, 30)}px)` }}>
        {fill(s, s.imagineLine)}
      </div>
      <ExamplePill s={s} top={1080} opacity={fadeIn(f, T.imagineIn + 8, 10)} />
    </AbsoluteFill>
  );
};

/* ---------------- scene 3 (12.5-23.5 s): day after day, the counter grows ---------------- */
const SceneDays: React.FC<{ s: Settings }> = ({ s }) => {
  const f = useCurrentFrame();
  const sched = daySchedule(s.days);
  const per = lossPerDay(s), total = totalLoss(s);
  const a = fadeIn(f, T.daysStart, 10) * (1 - fadeIn(f, T.outroIn - 6, 10));

  const idx = Math.max(0, sched.findIndex(d => f >= d.start && f < d.end));
  const cur = f >= T.daysEnd ? sched[sched.length - 1] : sched[idx];
  const p = f >= T.daysEnd ? 1 : (f - cur.start) / cur.frames;
  const dayNo = cur.day;
  const counted = (dayNo - 1) * per + per * ease(p, DAY_PHASE.countFrom, DAY_PHASE.countTo, 0, 1);
  const shown = f < T.daysStart ? 0 : counted;
  const heat = shown / total;
  const color = interpolateColors(heat, [0, 0.35, 1], [COLORS.coral, "#ff5a4a", COLORS.loss]);
  const bump = Math.sin(Math.PI * Math.min(1, Math.max(0, (p - DAY_PHASE.countFrom) / (1 - DAY_PHASE.countFrom))));
  const settle = f >= T.daysEnd ? ease(f, T.daysEnd, T.daysEnd + 12, 1, 0) : 1;
  const counterScale = 1 + 0.06 * bump * settle + 0.03 * heat;

  // agent mini-visit inside the day
  const ax = p < DAY_PHASE.arriveEnd ? ease(p, 0, DAY_PHASE.arriveEnd, LANE_X, DOOR_X)
    : p < DAY_PHASE.leaveFrom ? DOOR_X : ease(p, DAY_PHASE.leaveFrom, 1, DOOR_X, LANE_X);
  const turned = ease(p, DAY_PHASE.leaveFrom - 0.06, DAY_PHASE.leaveFrom, 0, 1);
  const crossK = ease(p, DAY_PHASE.crossAt, Math.min(1, DAY_PHASE.crossAt + 0.12), 0, 1, OUT);
  const visiting = p > DAY_PHASE.arriveEnd * 0.8 && p < 0.92;
  const slide = cur.frames >= 10 ? ease(p, 0, 0.25, 22, 0, OUT) : 0;
  const CARD_TOP = 870;

  return (
    <AbsoluteFill style={{ opacity: a }}>
      <ExamplePill s={s} top={262} opacity={1} />

      {/* day number, left */}
      <div style={{ position: "absolute", left: 90, top: 370, fontFamily: FONT.display, color: COLORS.muted, fontSize: 40, letterSpacing: "0.16em", textTransform: "uppercase" }}>
        {s.dayLabel}
      </div>
      <div style={{ position: "absolute", left: 84, top: 420, fontFamily: FONT.display, fontSize: 210, lineHeight: 1, color: COLORS.text,
        transform: `translateY(${slide}px)`, fontVariantNumeric: "tabular-nums" }}>
        {dayNo}
      </div>

      {/* lost-money counter, right */}
      <div style={{ position: "absolute", right: 90, top: 370, fontFamily: FONT.display, color: COLORS.muted, fontSize: 40, letterSpacing: "0.16em", textTransform: "uppercase" }}>
        {s.lostLabel}
      </div>
      <div style={{ position: "absolute", right: 90, top: 440, fontFamily: FONT.display, fontSize: 150, lineHeight: 1.1, color,
        transform: `scale(${counterScale})`, transformOrigin: "100% 50%", fontVariantNumeric: "tabular-nums",
        textShadow: `0 0 ${30 + 50 * heat}px rgba(255,61,61,${0.25 + 0.4 * heat})` }}>
        {minusMoney(s, shown)}
      </div>

      {/* one dot per day */}
      <div style={{ position: "absolute", left: 90, right: 90, top: 680, display: "flex", flexWrap: "wrap", gap: 14 }}>
        {sched.map(d => {
          const done = f >= d.start + d.frames * DAY_PHASE.countTo || f >= T.daysEnd;
          const live = d.day === dayNo && !done;
          return <div key={d.day} style={{ width: 40, height: 40, borderRadius: 12,
            background: done ? COLORS.loss : live ? "rgba(255,61,61,0.45)" : "rgba(255,244,240,0.07)",
            boxShadow: done ? "0 0 16px rgba(255,61,61,0.45)" : "none" }} />;
        })}
      </div>

      {/* the daily visit */}
      <Card top={CARD_TOP} height={420} glow={visiting && f < T.daysEnd ? "coral" : "none"}>
        <CardHead name={s.storeName}><SalesCounter s={s} value={0} /></CardHead>
        {s.checks.map((c, i) => (
          <div key={i} style={{ display: "flex", alignItems: "center", gap: 18, padding: "8px 0", fontSize: checksFont(s.checks), whiteSpace: "nowrap" }}>
            <Mark ok={false} scale={0.4 + 0.6 * crossK} />
            <span style={{ color: COLORS.muted }}>{c.label}: </span>
            <span style={{ color: COLORS.loss, opacity: crossK }}>{c.value}</span>
          </div>
        ))}
      </Card>
      {f < T.daysEnd && <Agent x={ax} y={CARD_TOP + 120} turned={turned} opacity={1} label={s.agentLabel} />}
    </AbsoluteFill>
  );
};

/* ---------------- scene 4 (23.5-28.5 s): the total, brand, QR ---------------- */
const QRCode: React.FC<{ text: string; size: number }> = ({ text, size }) => {
  const q = QR.encode(text) as { size: number; modules: boolean[][] };
  const quiet = 4, n = q.size + quiet * 2;
  const cells: React.ReactNode[] = [];
  q.modules.forEach((row, y) => row.forEach((on, x) => {
    if (on) cells.push(<rect key={`${x}-${y}`} x={x + quiet} y={y + quiet} width={1.02} height={1.02} />);
  }));
  return (
    <svg width={size} height={size} viewBox={`0 0 ${n} ${n}`} shapeRendering="crispEdges" style={{ display: "block" }}>
      <rect width={n} height={n} fill="#fbf5f3" />
      <g fill={COLORS.bg}>{cells}</g>
    </svg>
  );
};

const SceneOutro: React.FC<{ s: Settings }> = ({ s }) => {
  const f = useCurrentFrame();
  const dark = fadeIn(f, T.outroIn, 15);
  return (
    <AbsoluteFill style={{ opacity: dark }}>
      <AbsoluteFill style={{ background: "radial-gradient(900px 900px at 50% 45%, rgba(255,61,61,0.10), transparent 60%), #0b080b" }} />
      <ExamplePill s={s} top={262} opacity={fadeIn(f, T.totalIn, 12)} />
      <div style={{ position: "absolute", top: 380, left: 0, right: 0, textAlign: "center", fontFamily: FONT.display, fontSize: 196, lineHeight: 1,
        color: COLORS.loss, textShadow: "0 0 70px rgba(255,61,61,0.55)", fontVariantNumeric: "tabular-nums",
        opacity: fadeIn(f, T.totalIn, 12), transform: `scale(${ease(f, T.totalIn, T.totalIn + 20, 0.9, 1, OUT)})` }}>
        {minusMoney(s, totalLoss(s))}
      </div>
      <div style={{ position: "absolute", top: 620, left: 80, right: 80, textAlign: "center", fontFamily: FONT.display, fontSize: 60,
        lineHeight: 1.15, color: COLORS.text, opacity: fadeIn(f, T.lineIn, 14), transform: `translateY(${rise(f, T.lineIn, 18, 20)}px)` }}>
        {s.totalLine}
      </div>
      <div style={{ position: "absolute", top: 800, left: 0, right: 0, display: "flex", justifyContent: "center", alignItems: "center", gap: 22,
        fontFamily: FONT.display, fontSize: 66, letterSpacing: "0.08em", color: COLORS.text,
        opacity: fadeIn(f, T.brandIn, 12), transform: `translateY(${rise(f, T.brandIn, 16, 18)}px)` }}>
        <span style={{ width: 32, height: 32, borderRadius: "50%", background: "radial-gradient(circle at 35% 30%, #fff2ec, #ff7d6e 45%, #a8443c)",
          boxShadow: "0 0 30px 6px rgba(255,125,110,0.5)" }} />
        {s.brand}
      </div>
      <div style={{ position: "absolute", top: 920, left: 0, right: 0, display: "flex", flexDirection: "column", alignItems: "center",
        opacity: fadeIn(f, T.qrIn, 12), transform: `scale(${ease(f, T.qrIn, T.qrIn + 16, 0.92, 1, OUT)})` }}>
        <div style={{ padding: 26, borderRadius: 32, background: "#fbf5f3", boxShadow: "0 40px 100px -40px rgba(255,125,110,0.6)" }}>
          <QRCode text={s.qrUrl} size={380} />
        </div>
        <div style={{ marginTop: 26, fontFamily: FONT.display, fontSize: 38, letterSpacing: "0.14em", textTransform: "uppercase", color: COLORS.muted }}>
          {s.qrCaption}
        </div>
      </div>
    </AbsoluteFill>
  );
};

/* ---------------- safe-zone debug overlay ---------------- */
const SafeZoneDebug: React.FC = () => (
  <AbsoluteFill style={{ pointerEvents: "none", zIndex: 100 }}>
    <div style={{ position: "absolute", left: 0, right: 0, top: 0, height: SAFE_ZONE.top, background: "rgba(0,160,255,0.18)" }} />
    <div style={{ position: "absolute", left: 0, right: 0, top: SAFE_ZONE.bottom, bottom: 0, background: "rgba(0,160,255,0.18)" }} />
    <div style={{ position: "absolute", left: 8, right: 8, top: SAFE_ZONE.top, height: SAFE_ZONE.bottom - SAFE_ZONE.top,
      border: "4px dashed #00a0ff", borderRadius: 8 }} />
    <div style={{ position: "absolute", left: 20, top: SAFE_ZONE.top + 8, color: "#00a0ff", fontFamily: "monospace", fontSize: 28 }}>
      SAFE ZONE {SAFE_ZONE.top}-{SAFE_ZONE.bottom}px
    </div>
  </AbsoluteFill>
);

/* ---------------- composition ---------------- */
export const LostMoney: React.FC<Settings> = (s) => {
  return (
    <AbsoluteFill style={{ backgroundColor: COLORS.bg, fontFamily: FONT.body, color: COLORS.text }}>
      <Background />
      {s.audio.src ? <Audio src={staticFile(s.audio.src)} volume={s.audio.volume} /> : null}
      <Camera from={T.agentIn} to={T.imagineIn} amount={0.03} originY={830}><SceneShop s={s} /></Camera>
      <Camera from={T.imagineIn} to={T.imagineOut} amount={0.04} originY={860}><SceneImagine s={s} /></Camera>
      <Camera from={T.daysStart} to={T.daysEnd} amount={0.035} originY={860}><SceneDays s={s} /></Camera>
      <Camera from={T.outroIn} to={T.end} amount={0.03} originY={860}><SceneOutro s={s} /></Camera>
      <Grain />
      {s.debugSafeZone ? <SafeZoneDebug /> : null}
    </AbsoluteFill>
  );
};
