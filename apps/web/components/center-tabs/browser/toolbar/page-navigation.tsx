"use client";

import { ArrowLeft, ArrowRight } from "lucide-react";
import { Button } from "@/components/ui/button";
import { HoverTip } from "@/components/ui/tooltip";
import { useTranslation } from "@/lib/i18n";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { navigationTarget } from "@/lib/tabs/navigation/selectors";
import styles from "../browser.module.css";

export function PageNavigation() {
  const { text } = useTranslation();
  const navigate = useCenterTabs(s => s.navigateHistory);
  const back = useCenterTabs(s => navigationTarget(s, -1) !== null);
  const forward = useCenterTabs(s => navigationTarget(s, 1) !== null);
  const backLabel = text("Back", "后退");
  const forwardLabel = text("Forward", "前进");
  return <div className={styles.sessionNavigation} role="group" aria-label={text("Page navigation", "页面导航")}>
    <HoverTip label={backLabel} side="bottom">
      <Button type="button" variant="ghost" size="icon-sm" disabled={!back}
        aria-label={backLabel} onClick={() => navigate(-1)}><ArrowLeft className="size-4" aria-hidden="true" /></Button>
    </HoverTip>
    <HoverTip label={forwardLabel} side="bottom">
      <Button type="button" variant="ghost" size="icon-sm" disabled={!forward}
        aria-label={forwardLabel} onClick={() => navigate(1)}><ArrowRight className="size-4" aria-hidden="true" /></Button>
    </HoverTip>
  </div>;
}
