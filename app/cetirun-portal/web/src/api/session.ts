// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { apiFetch } from "./fetch";

/** Revoke instance families before clearing the Portal login and navigating. */
export async function signOutPlatform(): Promise<string> {
  const response = await apiFetch("/api/v1/instance-auth/logout", { method: "POST" });
  if (!response.ok) throw new Error("Platform sign-out failed. Please try again.");
  return "/oauth2/sign_in";
}
