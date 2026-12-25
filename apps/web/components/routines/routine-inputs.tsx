"use client";

/** The inputs of a run or a schedule: a field for each, with its default as the placeholder. */
import { useId } from "react";

import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useTranslation } from "@/lib/i18n";
import type { RoutineInput } from "@/lib/routines/routines";

/** The first input without a value and without a default, if any. */
export function missingInput(inputs: RoutineInput[], values: Record<string, string>): RoutineInput | undefined {
  return inputs.find((input) => !input.default && !values[input.name]?.trim());
}

/** The values to send: only what was filled in, so a default that changes later still applies. */
export function filled(inputs: RoutineInput[], values: Record<string, string>): Record<string, string> {
  return Object.fromEntries(inputs.map(({ name }) => [name, values[name]?.trim() ?? ""]).filter(([, value]) => value));
}

export function RoutineInputs({ inputs, values, disabled, onChange }: {
  inputs: RoutineInput[];
  values: Record<string, string>;
  disabled?: boolean;
  onChange: (values: Record<string, string>) => void;
}) {
  const { text } = useTranslation();
  const id = useId();
  return (
    <>
      {inputs.map((input, index) => (
        <div key={input.name} className="flex flex-col gap-1.5">
          <Label htmlFor={`${id}-${input.name}`}>
            {input.name}
            {input.default ? null : <span className="font-normal text-text-muted">{text("required", "必填")}</span>}
          </Label>
          <Input
            id={`${id}-${input.name}`}
            autoFocus={index === 0}
            disabled={disabled}
            required={!input.default}
            aria-describedby={input.description ? `${id}-${input.name}-about` : undefined}
            value={values[input.name] ?? ""}
            placeholder={input.default}
            onChange={(event) => onChange({ ...values, [input.name]: event.target.value })}
          />
          {input.description ? (
            <p id={`${id}-${input.name}-about`} className="text-fs-xs text-text-muted">{input.description}</p>
          ) : null}
        </div>
      ))}
    </>
  );
}
