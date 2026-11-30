// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { useSearchParams } from "react-router-dom";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import {
  Button,
  Field,
  Input,
  Link,
  MessageBar,
  Select,
  Spinner,
  Table,
  TableBody,
  TableCell,
  TableHeader,
  TableHeaderCell,
  TableRow,
  Text,
} from "@fluentui/react-components";
import { Dismiss12Regular } from "@fluentui/react-icons";
import {
  getAdminUsage,
  getUsage,
  type UsageFilters,
  type UsageGroup,
  type UsageGroupBy,
  type UsageQuery,
  type UsageReport as Report,
} from "../api/usage";
import { StatusLabel } from "./StatusLabel";
import { CoverageGaps } from "./UsageCoverageGaps";
import {
  ADMIN_GROUPINGS,
  coverageSentence,
  drillDown,
  earliestDay,
  formatCount,
  formatSpend,
  formatTokens,
  GROUPING_LABELS,
  groupName,
  incompleteSentence,
  presetPeriod,
  routeLabel,
  todayUTC,
  unavailableText,
  USER_GROUPINGS,
  userNote,
  type PeriodPreset,
} from "../utils/usage";

type Preset = PeriodPreset | "custom";

const PRESETS: Array<{ value: Preset; label: string }> = [
  { value: "thisMonth", label: "This month" },
  { value: "lastMonth", label: "Last month" },
  { value: "last90", label: "Last 90 days" },
  { value: "custom", label: "Custom dates" },
];

const FILTER_LABELS: Record<keyof UsageFilters, string> = { team: "Team", user: "User", agent: "Agent", model: "Model", copilot: "Route" };

/** Maximum groups with pages, as the API pages them. */
const MAX_GROUPS = 1000;

function Metric({ label, value, note }: { label: string; value: string; note?: string }) {
  return (
    <div className="usage-metric">
      <span className="usage-metric-label">{label}</span>
      <span className="usage-metric-value">{value}</span>
      {note && <span className="portal-note">{note}</span>}
    </div>
  );
}

/** The first cell of a group: its name, what it is, and its drill-down. */
function GroupName({ group, groupBy, label, incomplete, onDrill, drillTitle }: {
  group: UsageGroup;
  groupBy: UsageGroupBy;
  label: string;
  incomplete: boolean;
  onDrill?: () => void;
  drillTitle?: string;
}) {
  return (
    <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-start", gap: 2 }}>
      {onDrill ? (
        <Link as="button" onClick={onDrill} title={drillTitle}>
          {label}
        </Link>
      ) : (
        <span>{label}</span>
      )}
      {groupBy === "agent" && group.key && group.displayName && group.displayName !== label && (
        <Text size={200}>{group.displayName}</Text>
      )}
      {groupBy === "agent" && !group.key && <Text size={200}>Keys that belong to no Agent</Text>}
      {groupBy === "agent" && group.current === false && <StatusLabel tone="subtle" size="small">Deleted</StatusLabel>}
      {groupBy === "user" && group.displayName && <Text size={200}>{group.displayName}</Text>}
      {groupBy === "user" && userNote(group.key) && <Text size={200}>{userNote(group.key)}</Text>}
      {groupBy === "model" && group.copilot && <StatusLabel tone="informative" size="small">GitHub Copilot</StatusLabel>}
      {groupBy === "day" && incomplete && <StatusLabel tone="warning" size="small">May be incomplete</StatusLabel>}
    </div>
  );
}

/**
 * A usage report of the AI Gateway: the totals of a period and one table of
 * groups, with filters set by drilling down into a group. The period, the
 * grouping, the filters and the page are in the address, so the browser's
 * back button returns from a drill-down.
 */
export function UsageReport({ admin }: { admin: boolean }) {
  const [search, setSearch] = useSearchParams();
  const groupings = admin ? ADMIN_GROUPINGS : USER_GROUPINGS;
  const filterNames: Array<keyof UsageFilters> = admin ? ["team", "user", "agent", "model", "copilot"] : ["agent", "model", "copilot"];
  const now = new Date();
  const preset = (PRESETS.some((option) => option.value === search.get("period")) ? search.get("period") : "thisMonth") as Preset;
  const range = preset === "custom"
    ? { fromDay: search.get("from") || presetPeriod("thisMonth", now).fromDay, toDay: search.get("to") || todayUTC(now) }
    : presetPeriod(preset, now);
  const requested = search.get("groupBy") as UsageGroupBy | null;
  const groupBy = requested && groupings.includes(requested) ? requested : groupings[0];
  const filters: UsageFilters = {};
  for (const name of filterNames) {
    const value = search.get(name);
    if (name === "copilot") {
      if (value === "true" || value === "false") filters.copilot = value;
    } else if (value) {
      filters[name] = value;
    }
  }
  const page = Math.max(1, Math.floor(Number(search.get("page"))) || 1);
  const query: UsageQuery = { ...range, groupBy, ...filters, page };
  const { data, isLoading, isFetching, isPlaceholderData, error } = useQuery<Report, Error>({
    queryKey: ["usage", admin ? "admin" : "user", query],
    queryFn: () => (admin ? getAdminUsage(query) : getUsage(query)),
    placeholderData: keepPreviousData,
    staleTime: 60_000,
  });

  const update = (changes: Record<string, string | undefined>, keepPage = false) => {
    const next = new URLSearchParams(search);
    for (const [name, value] of Object.entries(changes)) {
      if (value) next.set(name, value);
      else next.delete(name);
    }
    if (!keepPage) next.delete("page");
    setSearch(next);
  };

  // While the next page or grouping loads, the table keeps showing the groups that it has, as they were grouped.
  const shown = data?.groupBy && groupings.includes(data.groupBy) ? data.groupBy : groupBy;
  const groups = data?.groups ?? [];
  const pageSize = data?.pageSize ?? 100;
  const paged = Math.min(data?.groupCount ?? 0, MAX_GROUPS);
  const incomplete = new Set(data?.coverage?.incompleteDays ?? []);
  const incompleteNote = incompleteSentence(data?.coverage);

  return (
    <div className="portal-stack">
      <div className="portal-filters">
        <Field label="Period">
          <Select
            value={preset}
            onChange={(event) => {
              const value = event.target.value as Preset;
              update(value === "custom" ? { period: value, from: range.fromDay, to: range.toDay } : { period: value, from: undefined, to: undefined });
            }}
          >
            {PRESETS.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
          </Select>
        </Field>
        {preset === "custom" && (
          <>
            <Field label="From (UTC)">
              <Input type="date" value={range.fromDay} min={earliestDay(now)} max={range.toDay} onChange={(_, value) => update({ from: value.value })} />
            </Field>
            <Field label="To (UTC)">
              <Input type="date" value={range.toDay} min={range.fromDay} max={todayUTC(now)} onChange={(_, value) => update({ to: value.value })} />
            </Field>
          </>
        )}
        <Field label="Group by">
          <Select value={groupBy} onChange={(event) => update({ groupBy: event.target.value })}>
            {groupings.map((grouping) => <option key={grouping} value={grouping}>{GROUPING_LABELS[grouping]}</option>)}
          </Select>
        </Field>
      </div>

      {Object.keys(filters).length > 0 && (
        <div className="portal-chips" role="group" aria-label="Filters">
          {filterNames.filter((name) => filters[name]).map((name) => {
            const value = name === "copilot" && filters.copilot ? routeLabel(filters.copilot) : search.get(`${name}Label`) || filters[name];
            return (
              <Button
                key={name}
                size="small"
                shape="circular"
                icon={<Dismiss12Regular />}
                iconPosition="after"
                aria-label={`Remove the filter ${FILTER_LABELS[name]}: ${value}`}
                onClick={() => update({ [name]: undefined, [`${name}Label`]: undefined })}
              >
                {FILTER_LABELS[name]}: {value}
              </Button>
            );
          })}
        </div>
      )}

      {isLoading && <Spinner label="Loading the usage..." />}
      {isPlaceholderData && isFetching && <Spinner size="tiny" label="Loading the usage..." labelPosition="after" />}
      {error && <MessageBar intent="error">Failed to load the usage: {error.message}</MessageBar>}
      {data && !data.available && (
        <MessageBar intent="info">{unavailableText(data.state)}{data.reason ? ` ${data.reason}` : ""}</MessageBar>
      )}

      {data?.available && data.totals && (
        <>
          <div className="usage-totals" role="group" aria-label="Totals" aria-busy={isFetching}>
            <Metric
              label="Spend (USD)"
              value={formatSpend(data.totals.spendUSD)}
              note={data.totals.copilotSpendUSD > 0 ? `${formatSpend(data.totals.copilotSpendUSD)} through GitHub Copilot` : undefined}
            />
            <Metric label="Requests answered" value={formatCount(data.totals.answered)} />
            <Metric label="Failed attempts" value={formatCount(data.totals.failedAttempts)} />
            <Metric label="Input / output tokens" value={`${formatTokens(data.totals.inputTokens)} / ${formatTokens(data.totals.outputTokens)}`} />
            <Metric label="Cached input tokens" value={formatTokens(data.totals.cachedTokens)} />
          </div>
          <p className="portal-note" style={{ margin: 0 }}>
            {data.period ? `${data.period.fromDay} to ${data.period.toDay}, in UTC. ` : ""}
            Usage comes from the request log of the AI Gateway and can be about a minute late. It is not an invoice.
            {" "}{coverageSentence(data.coverage)}{incompleteNote ? ` ${incompleteNote}` : ""}
          </p>
          <CoverageGaps coverage={data.coverage} />
          <div className="portal-table-scroll">
            <Table aria-label={`Usage by ${GROUPING_LABELS[shown].toLowerCase()}`} style={{ minWidth: 770 }}>
              <TableHeader>
                <TableRow>
                  <TableHeaderCell>{GROUPING_LABELS[shown]}</TableHeaderCell>
                  <TableHeaderCell style={{ width: 96 }}>Answered</TableHeaderCell>
                  <TableHeaderCell style={{ width: 112 }}>Failed attempts</TableHeaderCell>
                  <TableHeaderCell style={{ width: 160 }}>Input / output tokens</TableHeaderCell>
                  <TableHeaderCell style={{ width: 120 }}>Cached input</TableHeaderCell>
                  <TableHeaderCell style={{ width: 150 }}>Spend (USD)</TableHeaderCell>
                </TableRow>
              </TableHeader>
              <TableBody>
                {groups.length === 0 && (
                  <TableRow>
                    <TableCell colSpan={6}>
                      <Text>No calls recorded in this period{Object.keys(filters).length > 0 ? " with these filters" : ""}.</Text>
                    </TableCell>
                  </TableRow>
                )}
                {groups.map((group) => {
                  const drill = drillDown(group, shown, groupings);
                  const label = groupName(group, shown, groups);
                  const route = drill?.copilot ? ` (${routeLabel(drill.copilot)})` : "";
                  return (
                    <TableRow key={`${group.key}:${group.copilot ?? ""}`}>
                      <TableCell>
                        <GroupName
                          group={group}
                          groupBy={shown}
                          label={label}
                          incomplete={incomplete.has(group.key)}
                          drillTitle={drill ? `Show the usage of ${label}${route} by ${GROUPING_LABELS[drill.groupBy].toLowerCase()}` : undefined}
                          onDrill={drill
                            ? () => update({
                              [drill.filter]: group.key,
                              [`${drill.filter}Label`]: label,
                              groupBy: drill.groupBy,
                              ...(drill.copilot ? { copilot: drill.copilot } : {}),
                            })
                            : undefined}
                        />
                      </TableCell>
                      <TableCell>{formatCount(group.answered)}</TableCell>
                      <TableCell>{formatCount(group.failedAttempts)}</TableCell>
                      <TableCell>{formatTokens(group.inputTokens)} / {formatTokens(group.outputTokens)}</TableCell>
                      <TableCell>{formatTokens(group.cachedTokens)}</TableCell>
                      <TableCell>
                        <div style={{ display: "flex", flexDirection: "column" }}>
                          <span>{formatSpend(group.spendUSD)}</span>
                          {shown !== "model" && group.copilotSpendUSD > 0 && (
                            <Text size={200}>{formatSpend(group.copilotSpendUSD)} through GitHub Copilot</Text>
                          )}
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
          {paged > pageSize && (
            <div className="portal-inline" role="group" aria-label="Pages">
              <Text>
                {formatCount((page - 1) * pageSize + 1)} to {formatCount(Math.min(page * pageSize, paged))} of {formatCount(paged)}
              </Text>
              <Button size="small" disabled={page <= 1} onClick={() => update({ page: String(page - 1) }, true)}>Previous</Button>
              <Button size="small" disabled={page * pageSize >= paged} onClick={() => update({ page: String(page + 1) }, true)}>Next</Button>
            </div>
          )}
          {data.truncated && (
            <MessageBar intent="info">
              This period has {formatCount(data.groupCount ?? 0)} groups. Only the first {formatCount(MAX_GROUPS)} have pages, and the
              totals count all of them. Use a filter to see the others.
            </MessageBar>
          )}
        </>
      )}
    </div>
  );
}
