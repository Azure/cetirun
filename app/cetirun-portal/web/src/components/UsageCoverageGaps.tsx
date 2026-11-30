// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import type { UsageCoverage } from "../api/usage";
import { formatCount, gapText } from "../utils/usage";

/**
 * The times of a period that the collection of the request log did not
 * cover, with their reasons. The usage of these times can be missing, so
 * zero there does not mean that there were no calls. Renders nothing without
 * such times.
 */
export function CoverageGaps({ coverage }: { coverage?: UsageCoverage }) {
  if (!coverage || coverage.gapCount === 0) return null;
  const listed = coverage.gaps.length;
  return (
    <details className="portal-note">
      <summary>Times that the collection did not cover: {formatCount(coverage.gapCount)}</summary>
      <ul style={{ margin: "4px 0 0", paddingLeft: 20 }}>
        {coverage.gaps.map((gap) => <li key={`${gap.from}/${gap.to}`}>{gapText(gap)}</li>)}
      </ul>
      {coverage.gapCount > listed && <p style={{ margin: "4px 0 0" }}>The list shows the earliest {formatCount(listed)}.</p>}
    </details>
  );
}
