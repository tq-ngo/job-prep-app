import { cookies, headers } from "next/headers";
import { redirect } from "next/navigation";
import DashboardNavbar from "@/components/DashboardNavbar";
import SkipLink from "@/components/SkipLink";
import { AuthProvider } from "@/context/AuthContext";
import {
  buildAuthResumeUrl,
  CSRF_COOKIE_NAME,
  RESUME_GUARD_COOKIE_NAME,
} from "@/lib/auth-cookies";
import { resolveServerSession } from "@/lib/server-api";
import { PATHNAME_HEADER, SESSION_INVALID_REASON } from "@/proxy";
import { safeNextPath } from "@/lib/urls";

export default async function ProtectedLayout({ children }: { children: React.ReactNode }) {
  const session = await resolveServerSession();

  if (session.status === "unauthenticated") {
    const [headerList, cookieStore] = await Promise.all([headers(), cookies()]);
    const pathname = safeNextPath(headerList.get(PATHNAME_HEADER), "/jobs");
    const hasRefreshHint = typeof cookieStore.has === "function"
      ? cookieStore.has(CSRF_COOKIE_NAME) && !cookieStore.has(RESUME_GUARD_COOKIE_NAME)
      : false;
    if (hasRefreshHint) {
      redirect(buildAuthResumeUrl(pathname));
    }
    redirect(`/login?next=${encodeURIComponent(pathname)}&reason=${SESSION_INVALID_REASON}`);
  }

  if (session.status === "unavailable") {
    const headerList = await headers();
    const pathname = safeNextPath(headerList.get(PATHNAME_HEADER), "/jobs");
    return (
      <div className="min-h-screen flex flex-col items-center justify-center bg-surface text-on-surface px-4">
        <main
          id="main"
          role="main"
          className="w-full max-w-md rounded-md bg-surface-container-low border border-outline-variant p-6 text-center"
        >
          <h1 className="text-title-large font-sans font-medium text-on-surface">
            Service temporarily unavailable
          </h1>
          <p className="mt-2 text-body-medium text-on-surface-variant">
            We couldn&apos;t verify your session right now. Please try again in a moment.
          </p>
          <div className="mt-5 flex items-center justify-center gap-3">
            <a
              href={pathname}
              className="inline-flex h-10 items-center justify-center rounded-full bg-primary px-5 text-label-large font-medium text-on-primary"
            >
              Retry
            </a>
            <a
              href="/login"
              className="inline-flex h-10 items-center justify-center rounded-full border border-outline px-5 text-label-large font-medium text-on-surface"
            >
              Sign in
            </a>
          </div>
        </main>
      </div>
    );
  }

  return (
    <AuthProvider initialUser={session.user}>
      <div className="min-h-screen flex flex-col bg-surface">
        <SkipLink />
        <DashboardNavbar />
        <main id="main" tabIndex={-1} className="flex-1 w-full bg-surface transition-colors duration-200 focus:outline-none">
          {children}
        </main>
      </div>
    </AuthProvider>
  );
}
