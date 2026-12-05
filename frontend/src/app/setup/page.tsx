'use client';

import React, { Suspense, useEffect, useState } from 'react';
import { useRouter, useSearchParams } from 'next/navigation';
import { useAuth } from '@/contexts/AuthContext';
import { validateInitialSetupRequest } from '@/lib/auth';
import type { InviteStatus } from '@/types';

/** First account setup page, opened only from the emailed one-time link. */
function InitialSetupForm() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const { completeInitialSetup, isLoggingIn, error } = useAuth();
  const token = searchParams.get('token') || '';
  const [status, setStatus] = useState<'checking' | 'ready' | 'invalid'>('checking');
  const [invite, setInvite] = useState<InviteStatus | null>(null);
  const [name, setName] = useState('');
  const [password, setPassword] = useState('');

  useEffect(() => {
    if (!token) return;
    let cancelled = false;
    validateInitialSetupRequest(token)
      .then((data) => {
        if (!cancelled) {
          setInvite(data);
          setStatus('ready');
        }
      })
      .catch(() => { if (!cancelled) setStatus('invalid'); });
    return () => { cancelled = true; };
  }, [token]);

  const effectiveStatus = token ? status : 'invalid';
  const onSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (await completeInitialSetup(token, name.trim(), password)) router.replace('/');
  };

  return (
    <main style={{ minHeight: '100vh', display: 'grid', placeItems: 'center', padding: 24, background: 'var(--bg-app)' }}>
      <section style={{ width: '100%', maxWidth: 440, padding: '40px 36px', textAlign: 'center', background: 'var(--bg-surface)', border: '1px solid var(--border-subtle)', borderRadius: 'var(--radius-lg)', boxShadow: 'var(--shadow-lg)' }}>
        <h1 style={{ color: 'var(--text-primary)', fontSize: 22, fontWeight: 800, marginBottom: 8 }}>Set up your Zellovest account</h1>
        {effectiveStatus === 'checking' && <p style={{ color: 'var(--text-secondary)' }}>Checking your setup link…</p>}
        {effectiveStatus === 'invalid' && <div role="alert" style={{ color: 'var(--color-danger)', padding: 12 }}>This setup link is invalid, expired, or already used. Return to sign in to request a new link.</div>}
        {effectiveStatus === 'ready' && invite && <>
          <p style={{ color: 'var(--text-secondary)', marginBottom: 24 }}>Create the first account for <strong>{invite.email}</strong>.</p>
          {error && <div role="alert" style={{ color: 'var(--color-danger)', marginBottom: 16 }}>{error}</div>}
          <form onSubmit={onSubmit} style={{ display: 'flex', flexDirection: 'column', gap: 14, textAlign: 'left' }}>
            <label style={{ fontSize: 12, fontWeight: 700 }}>Full name
              <input required autoComplete="name" value={name} onChange={(event) => setName(event.target.value)} style={{ display: 'block', width: '100%', marginTop: 6, padding: 11, border: '1px solid var(--border-subtle)', borderRadius: 'var(--radius-sm)' }} />
            </label>
            <label style={{ fontSize: 12, fontWeight: 700 }}>Password (at least 8 characters)
              <input required minLength={8} type="password" autoComplete="new-password" value={password} onChange={(event) => setPassword(event.target.value)} style={{ display: 'block', width: '100%', marginTop: 6, padding: 11, border: '1px solid var(--border-subtle)', borderRadius: 'var(--radius-sm)' }} />
            </label>
            <button type="submit" disabled={isLoggingIn} style={{ marginTop: 8, padding: 13, color: '#fff', background: 'var(--color-brand)', borderRadius: 'var(--radius-md)', fontWeight: 700, cursor: isLoggingIn ? 'wait' : 'pointer' }}>
              {isLoggingIn ? 'Creating account…' : 'Create account'}
            </button>
          </form>
        </>}
        <p style={{ marginTop: 24, color: 'var(--text-muted)', fontSize: 12 }}>Your password is private and is never sent to the person who configured this workspace.</p>
      </section>
    </main>
  );
}

/** Keep useSearchParams inside Suspense for Next client rendering. */
export default function InitialSetupPage() {
  return <Suspense fallback={<main style={{ minHeight: '100vh', display: 'grid', placeItems: 'center' }}>Loading setup…</main>}><InitialSetupForm /></Suspense>;
}
