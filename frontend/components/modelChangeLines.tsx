import React from 'react';
import { ReferenceLine, Label } from 'recharts';
import { tokens } from '../theme';

// Dates (publish-date axis) where the scoring model changed. Scores on either
// side of a line come from different instruments: compare averages with care,
// and don't compare score spread or positive/negative shares across it.
//
// 2026-12-12: OpenAI retired gpt-5-nano; articles are now scored by Claude
// Haiku 5.5 (switched 2026-12-16; the Dec 12-16 backlog was scored by Haiku).
// Dec 11 publishes are a mix of both models; Dec 12 is the first day scored
// entirely by the new one.
export const MODEL_CHANGES: { date: string; label: string }[] = [
  { date: '2026-12-12', label: 'new scoring model' },
];

/**
 * Thin vertical markers for a category date axis ("YYYY-MM-DD" values).
 * Recharts only draws a category ReferenceLine on a value present in the data,
 * and daily series have gaps, so each marker snaps to the first date on or
 * after the change. Nothing is drawn unless the series spans the change.
 * Returns an array (not a Fragment) - Recharts flattens arrays of children.
 */
export function modelChangeLines(dates: string[], yAxisId?: string): React.ReactElement[] {
  const sorted = [...dates].sort();
  if (!sorted.length) return [];
  return MODEL_CHANGES.flatMap((change) => {
    const at = sorted.find((d) => d >= change.date);
    if (!at || sorted[0] >= change.date) return [];
    return [
      <ReferenceLine
        key={`model-change-${change.date}`}
        x={at}
        yAxisId={yAxisId}
        stroke={tokens.inkMuted}
        strokeWidth={1}
        strokeOpacity={0.7}
      >
        <Label
          value={change.label}
          position="insideTopRight"
          style={{ fill: tokens.inkMuted, fontSize: 10, fontFamily: 'monospace' }}
        />
      </ReferenceLine>,
    ];
  });
}
