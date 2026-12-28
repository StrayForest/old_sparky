import type { Metadata } from "next";
import { cookies, headers } from "next/headers";
import { connection } from "next/server";
import { type ReactNode } from "react";
import { AuthProvider } from "@/components/auth/auth-provider";
import { I18nProvider } from "@/components/i18n-provider";
import { SiteFooter } from "@/components/layout/site-footer";
import { SiteHeader } from "@/components/layout/site-header";
import { CspNonceProvider } from "@/components/security/csp-nonce-provider";
import { CspRouteAnnouncer } from "@/components/security/csp-route-announcer";
import { getServerAuthBootstrap, platformSessionCookieName } from "@/lib/server-auth";
import {
  isSsrTraceSampled,
  measureSsrStage,
  recordSsrPoint,
  recordSsrRequestTimeline,
  recordSsrStage,
  runWithSsrTrace
} from "@/lib/server-ssr-observability";
import "./globals.css";
import "./theme-modern.css";
import "@/components/profile/account-identities.css";
import "@/components/tournaments/tournament-card.css";

export const metadata: Metadata = {
  title: {
    default: "Old Sparky Arena",
    template: "%s | Old Sparky Arena"
  },
  description: "Турнирная арена сообщества Old Sparky"
};

export default async function RootLayout({
  children
}: Readonly<{
  children: ReactNode;
}>) {
  await connection();
  const [requestHeaders, requestCookies] = await Promise.all([headers(), cookies()]);
  const renderRoot = (
    nonce: string | null,
    initialAuth: Awaited<ReturnType<typeof getServerAuthBootstrap>>
  ) => (
    <html lang="ru">
      <body>
        <CspNonceProvider nonce={nonce}>
          <CspRouteAnnouncer />
          <AuthProvider initialStatus={initialAuth.status} initialUser={initialAuth.user}>
            <I18nProvider>
              <SiteHeader />
              {children}
              <SiteFooter />
            </I18nProvider>
          </AuthProvider>
        </CspNonceProvider>
      </body>
    </html>
  );

  return runWithSsrTrace(requestHeaders, async () => {
    const startedAt = await isSsrTraceSampled() ? performance.now() : null;
    await recordSsrRequestTimeline();
    await recordSsrPoint("root_layout_start", 0);
    const nonce = requestHeaders.get("x-nonce");
    const cookieHeader = requestCookies.toString();
    const initialAuth = requestCookies.has(platformSessionCookieName())
      ? await measureSsrStage("auth_bootstrap", () => getServerAuthBootstrap(cookieHeader))
      : { status: "anonymous" as const, user: null };
    const rendered = renderRoot(nonce, initialAuth);
    if (startedAt !== null) {
      await recordSsrStage("root_layout", performance.now() - startedAt);
    }
    await recordSsrPoint("react_render_unattributed_start");
    return rendered;
  });
}
