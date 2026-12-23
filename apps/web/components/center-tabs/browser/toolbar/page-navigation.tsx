"use client";

import { ArrowLeft, ArrowRight } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useTranslation } from "@/lib/i18n";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { navigationTarget } from "@/lib/tabs/navigation/selectors";
import styles from "../browser.module.css";

export function PageNavigation() {
  const { text } = useTranslation();
  const navigate = useCenterTabs(s => s.navigateHistory);
  const back = useCenterTabs(s => navigationTarget(s, -1) !== null);
  const forward = useCenterTabs(s => navigationTarget(s, 1) !== null);
  return <div className={styles.sessionNavigation} role="group" aria-label={text("Page navigation", "页面导航")}>
    <Button type="button" variant="ghost" size="icon-sm" disabled={!back} title={text("Back", "后退")}
      aria-label={text("Back", "后退")} onClick={() => navigate(-1)}><ArrowLeft className="size-4" aria-hidden="true" /></Button>
    <Button type="button" variant="ghost" size="icon-sm" disabled={!forward} title={text("Forward", "前进")}
      aria-label={text("Forward", "前进")} onClick={() => navigate(1)}><ArrowRight className="size-4" aria-hidden="true" /></Button>
  </div>;
}
