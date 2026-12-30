// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { Field, Input } from "@fluentui/react-components";

export function validContextMountPath(value: string) {
  return value === "" || (value.length <= 256 &&
    /^\/opt\/[A-Za-z0-9_-][A-Za-z0-9._-]*(\/[A-Za-z0-9_-][A-Za-z0-9._-]*)*$/.test(value) &&
    value !== "/opt/cetirun-memory" && !value.startsWith("/opt/cetirun-memory/"));
}

export function ContextMountPathField({ value, onChange, disabled }: {
  value: string;
  onChange: (path: string) => void;
  disabled?: boolean;
}) {
  return (
    <Field
      label="Context mount path (optional)"
      hint="Leave blank for a read-only ~/.agents. To keep it writable, choose a directory under /opt. The image must load instructions and skills from CETIRUN_CONTEXT_ROOT."
      validationMessage={validContextMountPath(value) ? undefined :
        "Choose a directory under /opt outside /opt/cetirun-memory. Use letters, numbers, dots, underscores or hyphens."}
    >
      <Input value={value} onChange={(_, data) => onChange(data.value)} disabled={disabled}
        placeholder="e.g. /opt/cetirun-context" maxLength={256} spellCheck={false} />
    </Field>
  );
}
