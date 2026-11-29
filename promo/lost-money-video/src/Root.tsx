import React from "react";
import { Composition } from "remotion";
import { LostMoney } from "./LostMoney";
import { SETTINGS, VIDEO } from "./settings";

export const RemotionRoot: React.FC = () => (
  <Composition
    id="LostMoney"
    component={LostMoney}
    width={VIDEO.width}
    height={VIDEO.height}
    fps={VIDEO.fps}
    durationInFrames={VIDEO.fps * VIDEO.seconds}
    defaultProps={SETTINGS}
  />
);
