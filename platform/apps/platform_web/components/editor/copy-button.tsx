"use client";

import { Check, Copy, KeyRound } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { copyTextToClipboard } from "@/lib/clipboard";

type CopyProps = {
  value: string;
  label: string;
  copiedLabel: string;
  className?: string;
  testId?: string;
  showCode?: boolean;
  showValue?: boolean;
};

export function CopyButton(props: CopyProps) {
  return <CopyValue key={props.value} {...props} />;
}

function CopyValue({ value, label, copiedLabel, className = "", testId, showCode, showValue }: CopyProps) {
  const [copied, setCopied] = useState(false);
  const generation = useRef(0);

  useEffect(() => {
    const timeout = copied ? window.setTimeout(() => setCopied(false), 3000) : undefined;
    return () => {
      generation.current++;
      window.clearTimeout(timeout);
    };
  }, [copied]);

  async function copy() {
    const id = ++generation.current;
    if (await copyTextToClipboard(value) && id === generation.current) setCopied(true);
  }

  const Icon = copied ? Check : showCode ? KeyRound : Copy;
  return (
    <button aria-label={copied ? copiedLabel : label} type="button" disabled={copied || !value}
      data-testid={testId} className={copied ? className + " copied" : className} onClick={() => void copy()}>
      {showValue && <span title={value}>{value}</span>}
      <Icon aria-hidden="true" size={showCode ? 16 : 17} />
      {showCode && <span>{value}</span>}
    </button>
  );
}
