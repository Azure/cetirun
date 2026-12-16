// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import type {
  SandboxHomeAccessMode,
  SandboxPoolOption,
  SandboxSpec,
  SandboxStorageClassOption,
  SandboxStorageOptions,
} from "./adminSandbox";

export interface FilteredSandboxStorageOptions {
  registered: boolean;
  poolTypeMismatch: boolean;
  selectedPool?: SandboxPoolOption;
  storageClasses: SandboxStorageClassOption[];
  homeAccessModes: SandboxHomeAccessMode[];
  defaultStorageClassName: string;
}

export function filterSandboxStorageOptions(
  options: SandboxStorageOptions,
  type: SandboxSpec["type"],
  pool = "",
): FilteredSandboxStorageOptions {
  const normalizedPool = pool.trim();
  if (!normalizedPool) {
    const modes = options.homeAccessModes[type] ?? [];
    const registered = modes.length > 0;
    const allowed = options.allowedHomeStorageClasses?.[type];
    const storageClasses = !registered
      ? []
      : allowed !== undefined
        ? options.storageClasses.filter((item) => allowed.includes(item.name))
        : options.storageClasses;
    const defaultStorageClassName = storageClasses.some((item) => item.name === options.defaultStorageClassName)
      ? options.defaultStorageClassName
      : "";
    return {
      registered,
      poolTypeMismatch: false,
      storageClasses,
      homeAccessModes: modes,
      defaultStorageClassName,
    };
  }
  const namedMatch = options.pools?.find((item) => item.name === normalizedPool);
  if (!namedMatch) {
    return {
      registered: false,
      poolTypeMismatch: false,
      storageClasses: [],
      homeAccessModes: [],
      defaultStorageClassName: "",
    };
  }
  if (namedMatch.type !== type) {
    return {
      registered: false,
      poolTypeMismatch: true,
      storageClasses: [],
      homeAccessModes: [],
      defaultStorageClassName: "",
    };
  }
  const storageClasses = options.storageClasses.filter((item) => namedMatch.allowedHomeStorageClasses.includes(item.name));
  const defaultStorageClassName = storageClasses.some((item) => item.name === options.defaultStorageClassName)
    ? options.defaultStorageClassName
    : "";
  return {
    registered: true,
    poolTypeMismatch: false,
    selectedPool: namedMatch,
    storageClasses,
    homeAccessModes: namedMatch.homeAccessModes,
    defaultStorageClassName,
  };
}
