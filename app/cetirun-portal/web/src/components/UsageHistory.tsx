// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { useQuery } from "@tanstack/react-query";
import {
  Spinner,
  Table,
  TableBody,
  TableCell,
  TableHeader,
  TableHeaderCell,
  TableRow,
  Text,
  tokens,
} from "@fluentui/react-components";
import { getAgentUsage, type AgentUsage, type DayUsage, type UsagePeriod } from "../api/usage";
import { useFeatures } from "../hooks/useFeatures";
import {
  attemptsSentence,
  coverageSentence,
  formatCount,
  formatSpend,
  formatTokens,
  incompleteSentence,
  spendSentence,
  tokensSentence,
  unavailableText,
} from "../utils/usage";
import { CoverageGaps } from "./UsageCoverageGaps";

/** The days of the Agent's usage history. */
export const HISTORY_DAYS = 30;

/** Each day of the period, in order, as YYYY-MM-DD. */
function periodDays(period: UsagePeriod): string[] {
  const days: string[] = [];
  const day = new Date(`${period.fromDay}T00:00:00Z`);
  const last = new Date(`${period.toDay}T00:00:00Z`);
  while (day <= last && days.length <= 400) {
    days.push(day.toISOString().slice(0, 10));
    day.setUTCDate(day.getUTCDate() + 1);
  }
  return days;
}

/** The spend of each day of the period, as bars; a day without rows has none. */
function SpendByDay({ period, days, incomplete }: { period: UsagePeriod; days: DayUsage[]; incomplete: Set<string> }) {
  const byDay = new Map(days.map((day) => [day.day, day]));
  const highest = Math.max(0, ...days.map((day) => day.spendUSD));
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
      <ul className="usage-days" aria-label="Spend by day">
        {periodDays(period).map((day) => {
          const usage = byDay.get(day);
          const spend = usage?.spendUSD ?? 0;
          const height = highest > 0 && spend > 0 ? Math.max(3, Math.round((spend / highest) * 44)) : 2;
          const label = `${day}: ${formatSpend(spend)} USD, ${formatCount(usage?.answered ?? 0)} answered${incomplete.has(day) ? ", may be incomplete" : ""}`;
          const classes = ["usage-day", spend > 0 ? "" : "usage-day--empty", incomplete.has(day) ? "usage-day--incomplete" : ""].filter(Boolean).join(" ");
          return <li key={day} className={classes} style={{ height }} aria-label={label} title={label} />;
        })}
      </ul>
      <Text size={200} style={{ color: tokens.colorNeutralForeground3 }}>
        Spend by day, {period.fromDay} to {period.toDay}. Lighter bars may be incomplete.
      </Text>
    </div>
  );
}

/** The usage of the Agent's last days, from the request log of the AI Gateway. */
function HistoryBody({ usage, days }: { usage: AgentUsage; days: number }) {
  if (!usage.available || !usage.totals || !usage.period) {
    return (
      <Text size={200} style={{ color: tokens.colorNeutralForeground3 }}>
        {unavailableText(usage.state)}{usage.reason ? ` ${usage.reason}` : ""}
      </Text>
    );
  }
  const models = usage.models ?? [];
  const copilot = models.some((model) => model.copilot);
  const incomplete = incompleteSentence(usage.coverage);
  return (
    <>
      <Text>{attemptsSentence(usage.totals)}; {spendSentence(usage.totals)}.</Text>
      <Text size={200}>{tokensSentence(usage.totals)}.</Text>
      {models.length === 0 ? (
        <Text size={200}>No calls recorded in the last {days} days.</Text>
      ) : (
        <div className="portal-table-scroll">
          <Table size="small" aria-label="Usage by model" style={{ minWidth: 680 }}>
            <TableHeader>
              <TableRow>
                <TableHeaderCell>Model</TableHeaderCell>
                <TableHeaderCell style={{ width: 96 }}>Answered</TableHeaderCell>
                <TableHeaderCell style={{ width: 120 }}>Failed attempts</TableHeaderCell>
                <TableHeaderCell style={{ width: 170 }}>Input / output tokens</TableHeaderCell>
                <TableHeaderCell style={{ width: 120 }}>Cached input</TableHeaderCell>
                <TableHeaderCell style={{ width: 110 }}>Spend (USD)</TableHeaderCell>
              </TableRow>
            </TableHeader>
            <TableBody>
              {models.map((model) => (
                <TableRow key={`${model.model}:${model.copilot}`}>
                  <TableCell>
                    {model.model}
                    {model.copilot && <span aria-label="through GitHub Copilot" title="Answered through GitHub Copilot"> *</span>}
                  </TableCell>
                  <TableCell>{formatCount(model.answered)}</TableCell>
                  <TableCell>{formatCount(model.failedAttempts)}</TableCell>
                  <TableCell>{formatTokens(model.inputTokens)} / {formatTokens(model.outputTokens)}</TableCell>
                  <TableCell>{formatTokens(model.cachedTokens)}</TableCell>
                  <TableCell>{formatSpend(model.spendUSD)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}
      <SpendByDay period={usage.period} days={usage.days ?? []} incomplete={new Set(usage.coverage?.incompleteDays ?? [])} />
      {copilot && (
        <Text size={200} style={{ color: tokens.colorNeutralForeground3 }}>
          * Answered through the owner's GitHub Copilot subscription. The budget counts the list price of the model.
        </Text>
      )}
      <Text size={200} style={{ color: tokens.colorNeutralForeground3 }}>
        Usage comes from the request log of the AI Gateway and can be about a minute late. It is not an invoice. {coverageSentence(usage.coverage)}
      </Text>
      {incomplete && <Text size={200} style={{ color: tokens.colorNeutralForeground3 }}>{incomplete}</Text>}
      <CoverageGaps coverage={usage.coverage} />
    </>
  );
}

/**
 * The usage history of an Agent: its last days in the AI Gateway request log,
 * in total, by model and by day. Renders nothing when the Portal does not
 * read the usage report. The UID keeps the history of a deleted Agent apart
 * from a new Agent with the same name.
 */
export function UsageHistory({ instanceName, uid, admin = false, days = HISTORY_DAYS }: {
  instanceName: string;
  uid: string;
  admin?: boolean;
  days?: number;
}) {
  const { data: features } = useFeatures();
  const enabled = Boolean(features?.usageReportEnabled);
  const { data, isLoading, error } = useQuery<AgentUsage, Error>({
    queryKey: ["usage", admin ? "admin" : "owner", "agent", instanceName, uid, days],
    queryFn: () => getAgentUsage(instanceName, days, admin),
    enabled,
    staleTime: 5 * 60_000,
  });
  if (!enabled) return null;
  return (
    <div role="group" aria-label={`Usage of the last ${days} days`} style={{ display: "flex", flexDirection: "column", gap: 8, marginTop: 8 }}>
      <h3 className="portal-subsection-title">Last {days} days</h3>
      {isLoading && <Spinner size="tiny" label="Loading the usage history..." labelPosition="after" />}
      {error && <Text size={200}>The usage history is not available: {error.message}</Text>}
      {data && <HistoryBody usage={data} days={days} />}
    </div>
  );
}
