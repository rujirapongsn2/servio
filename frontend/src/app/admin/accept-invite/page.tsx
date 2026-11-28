"use client";

import Link from "next/link";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/Button";
import { useAdminLocale } from "@/lib/admin-locale";

export default function AcceptInvite() {
  const { locale } = useAdminLocale();
  const tr = (th: string, en: string) => locale === "th" ? th : en;
  const [token, setToken] = useState<string>();
  const [password, setPassword] = useState("");
  const [result, setResult] = useState<{ kind: "created"; username: string } | { kind: "invalid" | "failed" }>();
  const [busy, setBusy] = useState(false);

  const initialized = useRef(false);
  useEffect(() => {
    if (initialized.current) return;
    initialized.current = true;
    const fragment = window.location.hash.slice(1);
    if (/^[A-Za-z0-9_-]{43}$/.test(fragment)) {
      setToken(fragment);
      window.history.replaceState(null, "", window.location.pathname);
    } else {
      setResult({ kind: "invalid" });
    }
  }, []);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token || busy) return;
    setResult(undefined);
    setBusy(true);
    try {
      const response = await fetch("/api/public/workspace-invites/accept", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token, password }),
        cache: "no-store",
      });
      if (!response.ok) {
        setResult({ kind: response.status === 404 || response.status === 409 ? "invalid" : "failed" });
        return;
      }
      const data: unknown = await response.json();
      if (typeof data !== "object" || data === null || !("username" in data) || typeof data.username !== "string") {
        setResult({ kind: "failed" });
        return;
      }
      setPassword("");
      setToken(undefined);
      setResult({ kind: "created", username: data.username });
    } catch {
      setResult({ kind: "failed" });
    } finally {
      setBusy(false);
    }
  }

  return <main className="grid min-h-dvh place-items-center bg-app p-4 text-fg">
    <section className="w-full max-w-md space-y-4 rounded-xl border border-hairline bg-surface p-6">
      <h1 className="text-xl font-semibold">{tr("ตอบรับคำเชิญ Servio", "Accept Servio invitation")}</h1>
      {result?.kind === "created" ? <p role="status">{tr("สร้างบัญชีแล้ว", "Account created")} <strong>{result.username}</strong></p>
        : result?.kind === "invalid" ? <p role="alert">{tr("ลิงก์นี้ใช้ไม่ได้หรือหมดอายุแล้ว", "This link is unavailable or expired.")}</p>
          : token && <form className="space-y-3" onSubmit={submit}>
            <label className="block text-sm">{tr("ตั้งรหัสผ่าน (อย่างน้อย 12 ตัวอักษร)", "Set a password (at least 12 characters)")}
              <input required minLength={12} maxLength={72} type="password" autoComplete="new-password" disabled={busy}
                value={password} onChange={event => setPassword(event.target.value)}
                className="mt-1 block w-full rounded-lg border border-control bg-surface px-3 py-2" />
            </label>
            {result?.kind === "failed" && <p role="alert">{tr("สร้างบัญชีไม่สำเร็จ โปรดลองอีกครั้ง", "Unable to create the account. Try again.")}</p>}
            <Button type="submit" disabled={busy || new TextEncoder().encode(password).length > 72}>{tr("สร้างบัญชี", "Create account")}</Button>
          </form>}
      <Link className="text-brand underline" href="/admin/login">{tr("ไปหน้าเข้าสู่ระบบ", "Go to sign in")}</Link>
    </section>
  </main>;
}
