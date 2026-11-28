"use client";

import { useEffect, useState } from "react";
import { isRow } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";

export function useLiveSessionAccess() {
  const [allowed, setAllowed] = useState<boolean>();
  useEffect(() => {
    const controller = new AbortController();
    workflowRequest("/auth/me", { signal: controller.signal }).then(account => {
      if (!controller.signal.aborted) setAllowed(isRow(account) && account.can_view_live_sessions === true);
    }).catch(() => { if (!controller.signal.aborted) setAllowed(false); });
    return () => controller.abort();
  }, []);
  return allowed;
}
