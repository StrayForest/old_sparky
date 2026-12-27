"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useState, type ComponentProps } from "react";

type IntentLinkProps = Pick<ComponentProps<typeof Link>, "aria-label" | "children" | "className"> & {
  href: string;
};

export function IntentLink({ href, ...props }: IntentLinkProps) {
  const pathname = usePathname();
  const [intent, setIntent] = useState<{ pathname: string; href: string } | null>(null);
  const active = intent !== null && intent.pathname === pathname && intent.href === href;
  // Shared layouts persist across navigations. Forget the previous intent
  // before committing the new route, without remounting a focused anchor.
  if (intent && !active) {
    setIntent(null);
  }
  const prepare = active ? undefined : () => setIntent({ pathname, href });

  return (
    <Link
      {...props}
      href={href}
      prefetch={active ? null : false}
      onFocus={prepare}
      onMouseEnter={prepare}
      onTouchStart={prepare}
    />
  );
}
