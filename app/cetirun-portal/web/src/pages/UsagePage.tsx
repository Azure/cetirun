// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { UsageReport } from "../components/UsageReport";

/** The AI Gateway usage of the signed-in user. */
export function UsagePage() {
  return (
    <div className="portal-page">
      <div className="portal-page-inner">
        <div className="portal-page-head">
          <h1 className="portal-page-title">Usage</h1>
        </div>
        <p className="portal-page-lede">
          The AI Gateway usage of your Agents. An Agent that you deleted shows Deleted. Select an Agent to see its models,
          and a model to see its days. The budget of an Agent is on its page.
        </p>
        <UsageReport admin={false} />
      </div>
    </div>
  );
}
