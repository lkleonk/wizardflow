import { Fragment, memo } from "react";
import { Handle, Position, type NodeProps } from "@xyflow/react";
import ErrorIcon from "@mui/icons-material/Error";
import Tooltip from "@mui/material/Tooltip";
import { TOOLTIP_TIMING } from "@/theme/muiTheme";
import styles from "./TraceNode.module.css";

export type TraceNodeState = "active" | "recent" | "normal";

export type TraceNodeData = {
  label: string;
  accent: string;
  kind?: string;
  state: TraceNodeState;
  /** 0 = most recent. Higher = further in the past → fainter glow. */
  recencyRank: number;
  selected: boolean;
  /** Text of the latest visit's failure, if it failed. */
  error?: string;
};

const handleSides = [
  { id: "left", position: Position.Left },
  { id: "right", position: Position.Right },
  { id: "top", position: Position.Top },
  { id: "bottom", position: Position.Bottom },
] as const;

// Glow falls off with recency; the most recent node glows most.
function recentGlow(accent: string, rank: number): string {
  const alpha = Math.max(0.06, 0.34 - rank * 0.09);
  return `0 0 14px ${withAlpha(accent, alpha)}`;
}

// Render a node label with a break opportunity after each underscore, so long
// snake_case names (e.g. "ed_info_response") wrap at the underscores rather than
// spilling past the node outline. Tokens with no underscores fall back to the
// `overflow-wrap: anywhere` rule on `.label`.
function labelWithBreaks(label: string) {
  return label.split("_").map((part, i) => (
    <Fragment key={i}>
      {i > 0 ? <>_<wbr /></> : null}
      {part}
    </Fragment>
  ));
}

function withAlpha(hex: string, alpha: number): string {
  // Expects #RRGGBB; falls back to the raw color if it's not that shape.
  const m = /^#([0-9a-f]{6})$/i.exec(hex);
  if (!m) return hex;
  const n = parseInt(m[1], 16);
  const r = (n >> 16) & 255;
  const g = (n >> 8) & 255;
  const b = n & 255;
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

function TraceNode({ data }: NodeProps) {
  const { label, accent, kind, state, recencyRank, selected, error } =
    data as unknown as TraceNodeData;

  const wrapperClass = [styles.wrapper, styles[state]]
    .filter(Boolean)
    .join(" ");

  // The selection ring is independent of the active/recent glow so a node can
  // show both at once (e.g. the active node is also auto-selected). Listing the
  // crisp ring first keeps it on top of any soft glow behind it. The ring color
  // is the theme's primary text color (near-white on dark, near-black on light)
  // via its CSS variable, so it adapts to the color scheme automatically.
  const shadows: string[] = [];
  if (selected) shadows.push("0 0 0 2px var(--mui-palette-text-primary)");
  if (state === "active") shadows.push(`0 0 18px ${withAlpha(accent, 0.55)}`);
  else if (state === "recent") shadows.push(recentGlow(accent, recencyRank));
  const boxShadow = shadows.length > 0 ? shadows.join(", ") : "none";

  return (
    <div
      className={wrapperClass}
      style={
        { "--accent": accent, boxShadow } as React.CSSProperties & {
          "--accent": string;
        }
      }
    >
      {handleSides.map(({ id, position }) => (
        <Fragment key={id}>
          <Handle
            id={`target-${id}`}
            type="target"
            position={position}
            className={styles.handle}
          />
          <Handle
            id={`source-${id}`}
            type="source"
            position={position}
            className={styles.handle}
          />
        </Fragment>
      ))}
      <Tooltip
        title={
          <span className={styles.tooltipContent}>
            <span className={styles.tooltipName}>{label}</span>
            {kind ? (
              <span className={styles.tooltipKind}>
                <span
                  className={styles.tooltipSwatch}
                  style={{ background: accent }}
                  aria-hidden="true"
                />
                {kind}
              </span>
            ) : null}
            {error ? <span className={styles.tooltipError}>{error}</span> : null}
          </span>
        }
        placement="top"
        arrow
        {...TOOLTIP_TIMING.explain}
      >
        <div className={styles.surface}>
          <span className={styles.dot} style={{ background: accent }} />
          <span className={styles.label}>{labelWithBreaks(label)}</span>
          {error ? (
            <ErrorIcon className={styles.errorBadge} titleAccess="Failed" />
          ) : null}
        </div>
      </Tooltip>
    </div>
  );
}

export default memo(TraceNode);
