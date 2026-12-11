// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { Field, Select } from "@fluentui/react-components";
import { useTeams } from "../hooks/useTeams";

interface TeamPickerProps {
  value: string;
  onChange: (value: string) => void;
  /** A required Team offers no "(none)" choice. */
  required?: boolean;
  /** Highlights whether Teams have a Sandbox configured when Kata is unavailable. */
  sandboxOnly?: boolean;
}

export function TeamPicker({ value, onChange, required = false, sandboxOnly = false }: TeamPickerProps) {
  const { data: teams = [], isLoading } = useTeams();
  const noTeams = required && !isLoading && teams.length === 0;
  const noSandboxTeams = sandboxOnly && !isLoading && teams.length > 0 && teams.every((t) => t.sandboxConfigured === false);
  const warningMessage = noTeams
    ? (sandboxOnly ? "No Teams exist yet. Ask an administrator to create a Team configured with a Sandbox." : "No Teams exist yet. Ask an administrator to create one.")
    : noSandboxTeams
      ? "No Teams are configured with a Sandbox yet. Ask an administrator to bind a Sandbox and Agent Policy to a Team."
      : undefined;

  return (
    <Field
      label={required ? "Team" : "Team (optional)"}
      required={required}
      validationState={warningMessage ? "warning" : undefined}
      validationMessage={warningMessage}
    >
      <Select
        value={value}
        onChange={(_, d) => onChange(d.value)}
        disabled={isLoading}
      >
        {required ? (
          <option value="" disabled>
            Choose a Team
          </option>
        ) : (
          <option value="">(none)</option>
        )}
        {teams.map((t) => (
          <option key={t.name} value={t.name}>
            {sandboxOnly && t.sandboxConfigured === false ? `${t.name} (no Sandbox)` : t.name}
          </option>
        ))}
      </Select>
    </Field>
  );
}
