/**
 * Field renderers for the function parameter form. One row per visible
 * param, dispatching by type to the right input element (bool toggle,
 * function-select dropdown, option chips, textarea, plain input).
 */
"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { Maximize2, Minimize2 } from "lucide-react";

import { useTranslation } from "@/lib/i18n";

import type { FnParam } from "@/lib/session-store";
import { useWindowGlobals } from "@/components/sidebar/use-window-globals";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { SimpleSelect } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { HoverTip } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";

import styles from "./fn-form.module.css";

function stripQuotes(s: string): string {
  return s.replace(/^["']|["']$/g, "");
}

export function FieldRow({
  param: p,
  value,
  setValue,
  error,
  noId,
}: {
  param: FnParam;
  value: string;
  setValue: (v: string) => void;
  error: boolean;
  /** When true, suppress the generated `id` attribute so the ghost
      overlay's inputs don't collide with the live form's. */
  noId?: boolean;
}) {
  const defaultVal = stripQuotes(p.default ?? "");
  const isBool = p.type === "bool" || p.type === "boolean";
  const isMultiline =
    p.multiline !== undefined
      ? p.multiline
      : !isBool && (p.type === "str" || p.type === "string" || !p.type);

  // Placeholder = raw default value (no "default:" prefix). It already
  // reads as ghost text inside the field — labelling it as "default" a
  // second time would be redundant noise; pressing Tab promotes the
  // ghost into the actual value.
  const placeholder = (() => {
    if (p.placeholder) return p.placeholder;
    if (defaultVal && defaultVal !== "None" && !defaultVal.startsWith("_")) {
      return defaultVal;
    }
    return "";
  })();

  const errorClass = error ? styles.inputError : "";

  // Tab autocomplete: when the field is empty and a default exists,
  // Tab inserts the default as the real value (rather than moving
  // focus). The placeholder ghost text becomes the actual content.
  const ghost = defaultVal && defaultVal !== "None" ? defaultVal : "";
  const onAutocompleteKey = (
    e: React.KeyboardEvent<HTMLInputElement | HTMLTextAreaElement>,
  ) => {
    if (e.key !== "Tab" || e.shiftKey) return;
    if (value !== "" || !ghost) return;
    e.preventDefault();
    setValue(ghost);
  };

  const fieldId = noId ? undefined : `fn-field-${p.name}`;
  let node: ReactNode;
  if (isBool) {
    node = <BoolToggle label={p.label ?? p.name} value={value} onChange={setValue} />;
  } else if (p.options_from === "functions") {
    node = (
      <FunctionSelect
        id={fieldId}
        name={p.name}
        className={cn("w-full", errorClass)}
        value={value}
        onChange={setValue}
      />
    );
  } else if (p.options && p.options.length > 0) {
    node = (
      <OptionChips
        name={p.name}
        options={p.options}
        value={value}
        onChange={setValue}
      />
    );
  } else if (isMultiline) {
    node = (
      <AutoTextarea
        id={fieldId}
        name={p.name}
        className={cn(styles.textarea, errorClass)}
        placeholder={placeholder}
        value={value}
        onChange={setValue}
        onKeyDown={onAutocompleteKey}
      />
    );
  } else {
    node = (
      <Input
        id={fieldId}
        name={p.name}
        autoComplete="off"
        className={cn("h-(--ui-button-h-lg) bg-bg-primary text-fs-base", errorClass)}
        placeholder={placeholder}
        value={value}
        onChange={(e) => setValue(e.target.value)}
        onKeyDown={onAutocompleteKey}
      />
    );
  }

  return (
    <div className={styles.field}>
      <FieldLabel p={p} />
      {node}
    </div>
  );
}

function FieldLabel({ p }: { p: FnParam }) {
  const { text } = useTranslation();
  // Mirrors the PyTorch-docs convention:
  //   param_name (type, optional) – description.
  // The default value isn't repeated here — the input below already
  // shows it as placeholder ghost text, and Tab autocompletes it into
  // the real value.
  const meta = [p.type || text("any", "任意"), p.required ? null : text("optional", "可选")]
    .filter(Boolean)
    .join(", ");
  // Full description goes into a tooltip — the visible line is mask-faded
  // on overflow, hovering reveals the full text with zero layout shift.
  const tooltip = p.description
    ? `${p.label ?? p.name} (${meta}) – ${p.description}`
    : `${p.label ?? p.name} (${meta})`;
  return (
    <div className={styles.label} data-fn-field-label data-tip={tooltip}>
      <span className={styles.labelName}>{p.label ?? p.name}</span>
      <span className={styles.labelMeta}>{` (${meta})`}</span>
      {p.description ? (
        <>
          <span className={styles.labelDash}>{" – "}</span>
          <span className={styles.labelDesc}>{p.description}</span>
        </>
      ) : null}
    </div>
  );
}

function BoolToggle({
  label,
  value,
  onChange,
}: {
  label: string;
  value: string;
  onChange: (v: string) => void;
}) {
  const { text } = useTranslation();
  const current = value === "True" ? "True" : "False";
  return (
    <ToggleGroup
      type="single"
      variant="segmented"
      size="sm"
      value={current}
      aria-label={label}
      className="w-fit"
      onValueChange={(next) => {
        if (next === "True" || next === "False") onChange(next);
      }}
    >
      <ToggleGroupItem value="True">{text("Yes", "是")}</ToggleGroupItem>
      <ToggleGroupItem value="False">{text("No", "否")}</ToggleGroupItem>
    </ToggleGroup>
  );
}

function FunctionSelect({
  id,
  name,
  className,
  value,
  onChange,
}: {
  id?: string;
  name?: string;
  className: string;
  value: string;
  onChange: (v: string) => void;
}) {
  const { text } = useTranslation();
  const { availableFunctions } = useWindowGlobals();
  const fns = availableFunctions.filter((f) => {
    const cat = f.category || "user";
    return cat !== "meta" && cat !== "builtin";
  });
  return (
    <SimpleSelect
      label={name}
      id={id}
      name={name}
      className={className}
      value={value}
      onValueChange={onChange}
      placeholder={text("Select…", "请选择…")}
      options={fns.map((f) => ({ value: f.name, label: f.name }))}
    />
  );
}

function OptionChips({
  name,
  options,
  value,
  onChange,
}: {
  name?: string;
  options: string[];
  value: string;
  onChange: (v: string) => void;
}) {
  const { text } = useTranslation();
  const knownMatch = options.includes(value);
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      {options.map((opt) => (
        <Button
          key={opt}
          type="button"
          variant={value === opt ? "default" : "elevated"}
          size="sm"
          aria-pressed={value === opt}
          onClick={() => onChange(opt)}
        >
          {opt}
        </Button>
      ))}
      <Input
        type="text"
        name={name ? `${name}_custom` : undefined}
        autoComplete="off"
        aria-label={text("Custom value", "自定义值")}
        className="h-(--ui-button-h-sm) w-[96px] bg-bg-primary text-fs-sm"
        placeholder={text("Custom…", "自定义…")}
        value={knownMatch ? "" : value}
        onChange={(e) => onChange(e.target.value.trim())}
      />
    </div>
  );
}

function AutoTextarea({
  id,
  name,
  className,
  placeholder,
  value,
  onChange,
  onKeyDown,
}: {
  id?: string;
  name?: string;
  className: string;
  placeholder: string;
  value: string;
  onChange: (v: string) => void;
  onKeyDown?: (e: React.KeyboardEvent<HTMLTextAreaElement>) => void;
}) {
  const { text } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const ref = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    const t = ref.current;
    if (!t) return;
    t.style.height = "";
    t.style.maxHeight = "";
  }, [expanded]);
  const label = expanded
    ? text("Collapse input", "收起输入框")
    : text("Expand input", "展开输入框");
  return (
    <div className={styles.textareaWrap} data-expanded={expanded ? "" : undefined}>
      <Textarea
        ref={ref}
        id={id}
        name={name}
        autoComplete="off"
        className={className}
        rows={2}
        placeholder={placeholder}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={onKeyDown}
      />
      <HoverTip label={label}>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          className="absolute top-1.5 right-1.5 z-10 text-text-secondary hover:text-text-bright"
          aria-label={label}
          aria-pressed={expanded}
          onClick={() => setExpanded((v) => !v)}
        >
          {expanded ? <Minimize2 size={12} aria-hidden="true" /> : <Maximize2 size={12} aria-hidden="true" />}
        </Button>
      </HoverTip>
    </div>
  );
}
