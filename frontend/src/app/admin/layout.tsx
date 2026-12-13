"use client";

import { useAdminLocale } from "@/lib/admin-locale";

import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter, usePathname } from "next/navigation";
import Link from "next/link";
import type { LucideIcon } from "lucide-react";
import {
  LayoutDashboard,
  Inbox,
  Workflow,
  LineChart,
  Puzzle,
  Settings,
  Phone,
  Users,
  UserCog,
  Shield,
  Menu,
  ChevronLeft,
  LogOut,
} from "lucide-react";
import { AdminLocaleProvider } from "@/lib/admin-locale";
import { TeamProvider } from "@/lib/team-context";
import { clearAdminSession, installSessionGuard, loginPathAfterExpiry, tokenExpired, useSessionExpiry } from "@/lib/admin-session";

installSessionGuard();
import TeamSwitcher from "@/components/TeamSwitcher";

type NavigationItem = {
  href: string;
  label: string;
  icon: LucideIcon;
  alternatePath?: string;
  visible?: boolean;
  beta?: boolean;
};

const WORKSPACE_ALLOWED_PATHS = ["/admin/analytics", "/admin/convoflow", "/admin/convohub", "/admin/people-access", "/admin/account"];
const OPERATOR_ALLOWED_PATHS = ["/admin/convoflow", "/admin/convohub", "/admin/people-access", "/admin/account"];

function shouldShowTeamContextSwitcher(pathname: string) {
  if (pathname.startsWith("/admin/tools/channels") || pathname.startsWith("/admin/tools/widget")) {
    return false;
  }

  return (
    pathname === "/admin/tools" ||
    pathname.startsWith("/admin/tools/new") ||
    /^\/admin\/tools\/[^/]+$/.test(pathname) ||
    pathname.startsWith("/admin/monitor") ||
    pathname.startsWith("/admin/analytics/legacy") ||
    /^\/admin\/agents\/[^/]+$/.test(pathname)
  );
}

function AdminLayoutInner({
  children,
}: {
  children: React.ReactNode;
}) {
  const { locale, copy, setLocale } = useAdminLocale();
  const router = useRouter();
  const pathname = usePathname();
  const [isAuthenticated, setIsAuthenticated] = useState(false);
  const [isLoading, setIsLoading] = useState(true);
  const [username, setUsername] = useState("");
  const [isSuperAdmin, setIsSuperAdmin] = useState(false);
  const [isOperatorOnly, setIsOperatorOnly] = useState(false);
  const [canViewConvoSight, setCanViewConvoSight] = useState(false);
  const [canViewWorkspaceFlows, setCanViewWorkspaceFlows] = useState(false);
  const [isWorkspaceOnly, setIsWorkspaceOnly] = useState(false);
  const [isViewerOnly, setIsViewerOnly] = useState(false);
  const [canManageUsers, setCanManageUsers] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  const publicPage = pathname === "/admin/login" || pathname === "/admin/accept-invite";
  const isWorkflow = /^\/admin\/teams\/\d+\/workflow$/.test(pathname);
  const isConvoFlow = pathname === "/admin/convoflow";
  // Work surfaces that need the full height: no top bar on desktop, language in the sidebar.
  const compactChrome = isConvoFlow || pathname === "/admin/convohub";
  const responsiveNavigation = isWorkflow || pathname === "/admin/settings" || pathname === "/admin/teams" || pathname === "/admin/tools/channels" || pathname === "/admin/convohub" || pathname === "/admin/people-access" || pathname.startsWith("/admin/analytics") || isConvoFlow;

  const expiring = useRef(false);
  const expireSession = useCallback(() => {
    if (expiring.current) return;
    expiring.current = true;
    clearAdminSession();
    setIsAuthenticated(false);
    router.replace(loginPathAfterExpiry(window.location));
  }, [router]);

  useEffect(() => {
    if (publicPage) expiring.current = false;
  }, [publicPage]);
  useSessionExpiry(!publicPage, expireSession);

  useEffect(() => {
    // Skip auth check for login page
    if (publicPage) {
      setIsLoading(false);
      return;
    }

    // Check if token exists
    const token = localStorage.getItem("adminToken");
    const storedUsername = localStorage.getItem("adminUsername");

    if (!token) {
      router.push("/admin/login");
      return;
    }
    if (tokenExpired(token)) {
      expireSession();
      return;
    }

    setIsAuthenticated(true);
    setUsername(storedUsername || "Admin");
    setIsSuperAdmin(localStorage.getItem("isSuperAdmin") === "1");
    setCanManageUsers(localStorage.getItem("canManageUsers") === "1");
    const workspaceOnly = localStorage.getItem("isWorkspaceOnly") === "1";
    setIsWorkspaceOnly(workspaceOnly);
    const operatorOnly = localStorage.getItem("isOperatorOnly") === "1";
    const viewerOnly = localStorage.getItem("isViewerOnly") === "1";
    setIsOperatorOnly(operatorOnly);
    setIsViewerOnly(viewerOnly);
    if (workspaceOnly && !WORKSPACE_ALLOWED_PATHS.includes(pathname)) {
      router.replace("/admin/convohub");
      return;
    }
    if (!workspaceOnly && operatorOnly && pathname !== "/admin/analytics" && !OPERATOR_ALLOWED_PATHS.some((path) => pathname.startsWith(path))) {
      router.replace("/admin/convohub");
      return;
    }
    setIsLoading(false);

    const refreshAccessFlags = async () => {
      try {
        const res = await fetch(`${window.location.origin}/api/admin/auth/me`, {
          headers: { Authorization: `Bearer ${token}` },
        });
        if (!res.ok) return;
        const data = await res.json();
        const nextSuperAdmin = data.is_super_admin === true;
        setCanViewConvoSight(data.can_view_convosight === true);
        setCanViewWorkspaceFlows(data.can_view_workspace_flows === true);
        const nextWorkspaceOnly = data.is_workspace_only === true;
        setIsWorkspaceOnly(nextWorkspaceOnly);
        localStorage.setItem("isWorkspaceOnly", nextWorkspaceOnly ? "1" : "0");
        const nextOperatorOnly = data.is_operator_only === true;
        const nextViewerOnly = data.is_viewer_only === true;
        const nextCanManageUsers = data.can_manage_users === true;
        setIsSuperAdmin(nextSuperAdmin);
        setIsOperatorOnly(nextOperatorOnly);
        setIsViewerOnly(nextViewerOnly);
        setCanManageUsers(nextCanManageUsers);
        localStorage.setItem("isSuperAdmin", nextSuperAdmin ? "1" : "0");
        localStorage.setItem("isOperatorOnly", nextOperatorOnly ? "1" : "0");
        localStorage.setItem("isViewerOnly", nextViewerOnly ? "1" : "0");
        localStorage.setItem("canManageUsers", nextCanManageUsers ? "1" : "0");
        if (nextWorkspaceOnly && !WORKSPACE_ALLOWED_PATHS.includes(pathname)) {
          router.replace("/admin/convohub");
        } else if (!nextWorkspaceOnly && nextOperatorOnly && pathname !== "/admin/analytics" && !OPERATOR_ALLOWED_PATHS.some((path) => pathname.startsWith(path))) {
          router.replace("/admin/convohub");
        }
      } catch {
        // Keep existing local access flags when refresh fails.
      }
    };
    refreshAccessFlags();

    // restore sidebar state
    try {
      const raw = localStorage.getItem("adminSidebarCollapsed");
      if (raw != null) setCollapsed(raw === "1" || raw === "true");
    } catch { }
  }, [expireSession, pathname, publicPage, router]);

  const handleLogout = () => {
    clearAdminSession();
    router.push("/admin/login");
  };

  useEffect(() => {
    if (!isViewerOnly) return;
    const actionPattern = /\b(add|create|save|new|delete)\b/i;
    const locked = new Map<HTMLElement, { disabled?: boolean; ariaDisabled: string | null; tabIndex: string | null }>();
    const lock = (element: HTMLButtonElement | HTMLAnchorElement) => {
      if (!locked.has(element)) locked.set(element, {
        disabled: element instanceof HTMLButtonElement ? element.disabled : undefined,
        ariaDisabled: element.getAttribute("aria-disabled"), tabIndex: element.getAttribute("tabindex"),
      });
      if (element instanceof HTMLButtonElement) {
        if (!element.disabled) element.disabled = true;
      } else {
        if (element.getAttribute("aria-disabled") !== "true") element.setAttribute("aria-disabled", "true");
        if (element.getAttribute("tabindex") !== "-1") element.setAttribute("tabindex", "-1");
      }
      for (const token of ["opacity-50", "cursor-not-allowed", "pointer-events-none"]) {
        if (!element.classList.contains(token)) element.classList.add(token);
      }
    };
    const unlock = (element: HTMLElement) => {
      const previous = locked.get(element);
      if (!previous) return;
      if (element instanceof HTMLButtonElement && previous.disabled !== undefined && element.disabled !== previous.disabled) element.disabled = previous.disabled;
      if (previous.ariaDisabled === null) element.removeAttribute("aria-disabled"); else element.setAttribute("aria-disabled", previous.ariaDisabled);
      if (previous.tabIndex === null) element.removeAttribute("tabindex"); else element.setAttribute("tabindex", previous.tabIndex);
      element.classList.remove("opacity-50", "cursor-not-allowed", "pointer-events-none");
      locked.delete(element);
    };
    const applyViewerActionLock = () => {
      document.querySelectorAll<HTMLButtonElement | HTMLAnchorElement>("button, a").forEach((element) => {
        const content = [element.textContent || "", element.getAttribute("title") || "", element.getAttribute("aria-label") || ""].join(" ");
        const shouldLock = element.dataset.viewerActionBypass !== "true" &&
          (element.dataset.adminWrite === "true" || actionPattern.test(content));
        if (shouldLock) lock(element); else unlock(element);
      });
    };
    applyViewerActionLock();
    const observer = new MutationObserver(applyViewerActionLock);
    observer.observe(document.body, { childList: true, subtree: true, characterData: true,
      attributes: true, attributeFilter: ["disabled", "aria-disabled", "title", "aria-label", "data-admin-write"] });
    return () => { observer.disconnect(); for (const element of locked.keys()) unlock(element); };
  }, [isViewerOnly, pathname, locale]);

  const toggleSidebar = () => {
    const next = !collapsed;
    setCollapsed(next);
    try {
      localStorage.setItem("adminSidebarCollapsed", next ? "1" : "0");
    } catch { }
  };

  // Show loading or login page without layout
  if (isLoading || publicPage) {
    return children;
  }

  // Show protected content with sidebar layout
  if (!isAuthenticated) {
    return null;
  }

  const navigation: { label: string; items: NavigationItem[] }[] = [
    { label: copy.customerOperations, items: [
      { href: "/admin/convohub", label: "ConvoHub", icon: Inbox },
      { href: "/admin/voip", label: "VoIP", icon: Phone, beta: true, visible: !isWorkspaceOnly && !isOperatorOnly },
    ] },
    { label: copy.automation, items: [
      { href: "/admin/teams", label: copy.teamAgents, icon: Users, visible: !isWorkspaceOnly && !isOperatorOnly },
      { href: "/admin/convoflow", label: "ConvoFlow", icon: Workflow, visible: canViewWorkspaceFlows || (!isWorkspaceOnly && !isOperatorOnly && !isViewerOnly) },
    ] },
    { label: copy.reporting, items: [
      { href: "/admin", label: copy.dashboard, icon: LayoutDashboard, visible: !isWorkspaceOnly && !isOperatorOnly },
      { href: "/admin/analytics", label: "ConvoSight", icon: LineChart, visible: canViewConvoSight || (!isWorkspaceOnly && !isOperatorOnly) },
    ] },
    { label: copy.channelAccess, items: [
      { href: "/admin/tools/channels", label: copy.channels, icon: Puzzle, alternatePath: "/admin/tools/widget", visible: !isWorkspaceOnly && !isOperatorOnly },
      { href: "/admin/people-access", label: copy.peopleAccess, icon: Shield },
    ] },
    { label: copy.platformAdministration, items: [
      { href: "/admin/users", label: copy.platformAccounts, icon: UserCog, visible: !isWorkspaceOnly && !isOperatorOnly && canManageUsers },
      { href: "/admin/settings", label: copy.settings, icon: Settings, alternatePath: "/admin/providers", visible: !isWorkspaceOnly && !isOperatorOnly && isSuperAdmin },
    ] },
  ];

  const language = <select aria-label={copy.language} value={locale}
    onChange={(event) => setLocale(event.target.value === "en" ? "en" : "th")}
    className="max-w-full rounded-md border border-control bg-surface px-1 py-1.5 text-xs text-fg">
    <option value="th">ไทย</option><option value="en">EN</option>
  </select>;

  return (
    <div lang={locale} className="min-h-screen bg-app text-fg" data-viewer-only={isViewerOnly ? "1" : "0"} data-workspace-only={isWorkspaceOnly ? "1" : "0"} data-operator-only={isOperatorOnly ? "1" : "0"}>
      {responsiveNavigation && mobileSidebarOpen && <button type="button" aria-label={copy.closeNavigation} onClick={() => setMobileSidebarOpen(false)} className="fixed inset-0 z-20 bg-slate-950/30 lg:hidden" />}
      {/* Sidebar */}
      <div
        className={`fixed inset-y-0 left-0 ${collapsed ? "w-16" : "w-64"} border-r border-hairline bg-app text-fg transition-all duration-200 z-20 ${responsiveNavigation && !mobileSidebarOpen ? "max-lg:-translate-x-full max-lg:invisible" : ""}`}
        onClick={(event) => { if (event.target instanceof Element && event.target.closest("a")) setMobileSidebarOpen(false); }}
      >
        <div className="flex flex-col h-full">
          {/* Header with logo */}
          <div className={`flex items-center border-b border-hairline ${compactChrome && collapsed ? "h-16 flex-col justify-center gap-1" : "h-20 justify-between px-4"}`}>
            <img
              src="/servio_logo.png"
              alt="Servio"
              className={`${collapsed ? "w-[40px]" : "w-[140px]"} h-auto transition-all`}
            />
            <button
              type="button"
              aria-label={collapsed ? copy.expandSidebar : copy.collapseSidebar}
              title={collapsed ? copy.expandSidebar : copy.collapseSidebar}
              onClick={toggleSidebar}
              className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-fg-2 press hover:bg-hover hover:text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand"
            >
              <ChevronLeft className={`size-3.5 transition-transform duration-200 ease-out ${collapsed ? "rotate-180" : ""}`} aria-hidden />
              <span className="sr-only">{collapsed ? copy.expandSidebar : copy.collapseSidebar}</span>
            </button>
          </div>

          {/* Navigation */}
          <nav aria-label={copy.navigation} data-compact-rail={compactChrome && collapsed}
            className={`group/nav flex-1 space-y-1 overflow-y-auto ${compactChrome && collapsed ? "px-2 py-3" : "px-3 py-4"}`}>
            {navigation.map(group => {
              const items = group.items.filter(item => item.visible !== false);
              if (!items.length) return null;
              return <div key={group.label} className={collapsed
                ? "border-t border-hairline pt-1 first:border-t-0 first:pt-0"
                : "pt-2 first:pt-0"}>
                {!collapsed && <p aria-hidden="true" className="m-0 px-3 py-1 text-xs font-semibold text-fg-2">{group.label}</p>}
                <div role="list" aria-label={group.label}>
                  {items.map(item => {
                    const paths = item.alternatePath ? [item.href, item.alternatePath] : [item.href];
                    const active = paths.some(path => pathname === path || (path !== "/admin" && pathname.startsWith(path + "/")));
                    return <div role="listitem" key={item.href}>
                      <NavLink item={item} collapsed={collapsed} active={active} />
                    </div>;
                  })}
                </div>
              </div>;
            })}
          </nav>

          {/* User info and logout */}
          <div className={`border-t border-hairline ${compactChrome && collapsed ? "p-2" : "p-4"}`}>
            <Link
              href="/admin/account"
              className={`flex items-center gap-2 rounded-md p-1.5 hover:bg-hover transition-colors ${compactChrome && collapsed ? "justify-center" : "-mx-1.5"}`}
              title={copy.accountSettings}
            >
              <div className="flex h-8 w-8 items-center justify-center rounded-full bg-hover text-sm font-semibold text-fg ring-1 ring-hairline">
                {username.charAt(0).toUpperCase()}
              </div>
              <div className={`text-sm font-medium text-charcoal ${collapsed ? "hidden" : "block"}`}>
                {username}
              </div>
            </Link>
            {compactChrome && <label className={`mt-2 hidden items-center gap-2 text-xs font-medium text-fg-2 lg:flex ${collapsed ? "justify-center" : ""}`}>
              {!collapsed && <span>{copy.language}</span>}{language}
            </label>}
            <button
              onClick={handleLogout}
              aria-label={copy.logout}
              title={copy.logout}
              className={`mt-2 flex w-full items-center gap-1.5 text-sm font-medium text-fg-2 hover:text-fg ${collapsed ? "min-h-8 justify-center rounded-md hover:bg-hover" : ""}`}
            >
              {collapsed ? <LogOut size={17} aria-hidden /> : <span>{copy.logout}</span>}
            </button>
          </div>
        </div>
      </div>

      {/* Main content */}
      <div
        className={`${responsiveNavigation ? collapsed ? "ml-0 lg:ml-16 [--admin-sidebar-width:0rem] lg:[--admin-sidebar-width:4rem]" : "ml-0 lg:ml-64 [--admin-sidebar-width:0rem] lg:[--admin-sidebar-width:16rem]" : collapsed ? "ml-16" : "ml-64"} transition-all duration-200 relative z-0 min-h-screen bg-app`}
        style={responsiveNavigation ? undefined : { "--admin-sidebar-width": collapsed ? "4rem" : "16rem" } as React.CSSProperties}
      >
        {/* Top bar */}
        <div className={`sticky top-0 z-10 flex items-center justify-end border-b border-hairline px-4 ${compactChrome ? "h-11 bg-surface lg:hidden" : "h-16 bg-app sm:px-8"}`}>
          {responsiveNavigation && <button type="button" aria-label={copy.openNavigation} aria-expanded={mobileSidebarOpen} onClick={() => setMobileSidebarOpen(true)} className="mr-auto inline-flex items-center gap-2 rounded-lg p-2 text-sm lg:hidden"><Menu className="h-5 w-5" />{copy.navigation}</button>}
          <label className="mr-3 flex items-center gap-2 text-xs font-medium text-fg-2">
            <span className="sr-only sm:not-sr-only">{copy.language}</span>
            {language}
          </label>
          {shouldShowTeamContextSwitcher(pathname) && (
            <TeamSwitcher label={copy.teamAgent} />
          )}
        </div>
        <main className={isConvoFlow ? undefined : compactChrome ? "p-3 sm:p-4" : responsiveNavigation ? "p-4 sm:p-6 lg:p-8" : "p-8"}>{children}</main>
      </div>
    </div>
  );
}

export default function AdminLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <AdminLocaleProvider>
      <TeamProvider>
        <AdminLayoutInner>{children}</AdminLayoutInner>
      </TeamProvider>
    </AdminLocaleProvider>
  );
}

function NavLink({ item, active, collapsed }: { item: NavigationItem; active: boolean; collapsed: boolean }) {
  const { href, label, icon: Icon, beta } = item;
  return (
    <Link
      href={href}
      className={`block rounded-lg px-3 py-2 text-sm font-medium press group-data-[compact-rail=true]/nav:grid group-data-[compact-rail=true]/nav:min-h-11 group-data-[compact-rail=true]/nav:place-items-center group-data-[compact-rail=true]/nav:p-0 ${active
        ? "bg-selected text-fg shadow-[inset_3px_0_0_var(--brand)]"
        : "text-charcoal hover:bg-hover hover:text-fg"
        }`}
      title={beta ? `${label} (Beta)` : label}
      aria-label={collapsed ? (beta ? `${label} (Beta)` : label) : undefined}
      aria-current={active ? "page" : undefined}
    >
      {collapsed ? (
        <span className="relative inline-flex w-full justify-center group-data-[compact-rail=true]/nav:w-auto">
          <Icon className={`size-5 group-data-[compact-rail=true]/nav:size-[13px] ${active ? "group-data-[compact-rail=true]/nav:text-brand" : ""}`} aria-hidden="true" />
          {beta && <span className="absolute -right-1 -top-1 size-2 rounded-full bg-[var(--tier-genai)]" aria-hidden="true" />}
        </span>
      ) : (
        <span className="flex items-center gap-3">
          <Icon className="size-5 shrink-0" aria-hidden="true" />
          <span>{label}</span>
          {beta && <span className="ml-auto rounded-md border border-[var(--tier-genai-tint)] bg-[var(--tier-genai-tint)] px-1.5 py-0.5 text-[10px] font-bold uppercase tracking-wide text-[var(--tier-genai)]">Beta</span>}
        </span>
      )}
    </Link>
  );
}
