"use client";

import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { useTranslation } from "@/lib/i18n";
import { changeCollection, createCollection, refusalText, type Collection } from "@/lib/knowledge/collections";

/** Name and description of a new collection, or of one that exists. Mounted while it is open. */
export function CollectionDialog({ collection, onSaved, onClose }: {
  collection?: Collection;
  onSaved: (saved: Collection) => void;
  onClose: () => void;
}) {
  const { t, text } = useTranslation();
  const [name, setName] = useState(collection?.name ?? "");
  const [description, setDescription] = useState(collection?.description ?? "");
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);

  async function submit() {
    if (busy) return;
    setBusy(true);
    setFailure(null);
    try {
      onSaved(collection ? await changeCollection(collection.id, { name, description }) : await createCollection({ name, description }));
      onClose();
    } catch (error) {
      setFailure(refusalText(error, text));
      setBusy(false);
    }
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent className="sm:max-w-[520px]">
        <DialogHeader>
          <DialogTitle>{collection ? text("Name and description", "名称和说明") : text("New collection", "新建知识库")}</DialogTitle>
          <DialogDescription>
            {text("The model reads both to decide when to search the collection.", "模型会根据名称和说明判断何时搜索此知识库。")}
          </DialogDescription>
        </DialogHeader>
        <form className="flex flex-col gap-4" onSubmit={(event) => { event.preventDefault(); void submit(); }}>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="collection-name">{text("Name", "名称")}</Label>
            <Input id="collection-name" autoFocus maxLength={80} value={name} aria-invalid={failure ? true : undefined}
              aria-describedby={failure ? "collection-failure" : undefined}
              onChange={(event) => { setName(event.target.value); setFailure(null); }} placeholder={text("Product manuals", "产品手册")} />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="collection-description">{text("Description (optional)", "说明（可选）")}</Label>
            <Textarea id="collection-description" rows={3} value={description} onChange={(event) => setDescription(event.target.value)}
              placeholder={text("Manuals and data sheets of the pumps we sell", "我们销售的水泵的手册和数据表")} />
          </div>
          {failure ? <div id="collection-failure" role="alert" className="text-fs-xs text-destructive">{failure}</div> : null}
          <DialogFooter>
            <Button type="button" variant="elevated" onClick={onClose}>{t("sidebar.cancel")}</Button>
            <Button type="submit" disabled={busy || !name.trim()}>{collection ? text("Save", "保存") : text("Create", "创建")}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
