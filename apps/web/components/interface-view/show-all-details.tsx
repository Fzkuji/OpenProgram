"use client";

/** The way back from the simple view, at the end of an opened list of steps:
 *  the full view shows the commands, arguments and results of these steps. */
import { Button } from "@/components/ui/button";
import { useTranslation } from "@/lib/i18n";
import { setSimpleView } from "@/lib/interface-view/save";

export function ShowAllDetails() {
  const { text } = useTranslation();
  return (
    <Button type="button" variant="link" size="xs" className="mt-1 px-0" onClick={() => void setSimpleView(false)}>
      {text("Show all details (full view)", "显示全部细节（完整视图）")}
    </Button>
  );
}
