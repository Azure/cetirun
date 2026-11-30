// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { UsageReport } from "../../components/UsageReport";

/** The AI Gateway usage of the cluster, for Portal administrators. */
export function UsagePage() {
  return (
    <div>
      <div className="portal-page-head">
        <h1 className="portal-page-title portal-page-title--section">Usage</h1>
      </div>
      <p className="portal-page-lede">
        The AI Gateway usage of every Agent, user, and Team of this cluster. Select a group to see its parts: a Team's
        users, a user's Agents, an Agent's models, and a model's days.
      </p>
      <UsageReport admin />
    </div>
  );
}
