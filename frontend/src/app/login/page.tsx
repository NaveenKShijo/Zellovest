'use client';

import React, { useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';
import { useAuth } from '@/contexts/AuthContext';
import { requestInitialSetupLink } from '@/lib/auth';

const DEMO_MODE = process.env.NEXT_PUBLIC_DEMO_MODE === 'true';
const DEMO_URL = process.env.NEXT_PUBLIC_DEMO_URL || '';

/**
 * Login page: custom email/password sign-in (invite-only onboarding —
 * there is no public signup; members join via an invite link).
 *
 * Member: POST /api/v1/auth/login → JWT + profile → AuthContext
 * persists the session → route to `/`. Errors render inline (401 shows
 * the backend's enumeration-safe "Invalid email or password.").
 */
export default function LoginPage() {
  const router = useRouter();
  const { login, loginDemo, isLoggingIn, error } = useAuth();
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [setupAvailable, setSetupAvailable] = useState(false);
  const [setupMessage, setSetupMessage] = useState('');
  const [setupBusy, setSetupBusy] = useState(false);

  useEffect(() => {
    if (DEMO_MODE) return;
    let cancelled = false;
    fetch(`${process.env.NEXT_PUBLIC_API_BASE || '/api'}/v1/auth/setup/status`, { cache: 'no-store' })
      .then((response) => response.ok ? response.json() as Promise<{ available: boolean }> : null)
      .then((data) => { if (!cancelled && data) setSetupAvailable(data.available); })
      .catch(() => undefined);
    return () => { cancelled = true; };
  }, []);

  const onRequestSetup = async () => {
    setSetupBusy(true);
    setSetupMessage('');
    try {
      setSetupMessage(await requestInitialSetupLink());
    } catch (err) {
      setSetupMessage(err instanceof Error ? err.message : 'Could not send the setup link.');
    } finally {
      setSetupBusy(false);
    }
  };

  const onSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const ok = await login(email.trim(), password);
    if (ok) router.replace('/');
  };

  /** Start a temporary demo session without asking for credentials. */
  const onStartDemo = async () => {
    if (await loginDemo()) router.replace('/');
  };

  return (
    <div
      style={{
        minHeight: '100vh',
        width: '100vw',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        backgroundColor: 'var(--bg-app)',
        padding: '24px',
      }}
    >
      <div
        aria-hidden="true"
        style={{
          position: 'fixed',
          inset: 0,
          zIndex: 0,
          background:
            'radial-gradient(ellipse 60% 50% at 15% 20%, rgba(113, 9, 30, 0.10), transparent), radial-gradient(ellipse 50% 60% at 85% 85%, rgba(215, 114, 134, 0.14), transparent)',
          pointerEvents: 'none',
        }}
      />

      <div
        style={{
          position: 'relative',
          zIndex: 1,
          width: '100%',
          maxWidth: '420px',
          backgroundColor: 'var(--bg-surface)',
          borderRadius: 'var(--radius-lg)',
          border: '1px solid var(--border-subtle)',
          boxShadow: 'var(--shadow-lg)',
          padding: '40px 36px 32px 36px',
          textAlign: 'center',
        }}
      >
        <div
          style={{
            width: '56px',
            height: '56px',
            margin: '0 auto 20px auto',
            borderRadius: 'var(--radius-md)',
            backgroundColor: 'var(--color-brand)',
            color: '#FFFFFF',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            fontWeight: 800,
            fontSize: '26px',
            letterSpacing: '-1px',
          }}
        >
          Z
        </div>

        <h1
          style={{
            fontSize: '22px',
            fontWeight: 800,
            color: 'var(--text-primary)',
            letterSpacing: '-0.4px',
            marginBottom: '6px',
          }}
        >
          Welcome to Zellovest
        </h1>
        <p style={{ fontSize: '13px', color: 'var(--text-secondary)', lineHeight: 1.5, marginBottom: '24px' }}>
          {DEMO_MODE ? 'Explore a sample procurement workspace. No account required.' : 'Sign in with your procurement account to continue.'}
        </p>

        {error && (
          <div
            role="alert"
            style={{
              textAlign: 'left',
              backgroundColor: 'var(--color-danger-subtle)',
              border: '1px solid var(--color-danger-border)',
              borderRadius: 'var(--radius-sm)',
              padding: '12px 14px',
              marginBottom: '20px',
              fontSize: '12.5px',
              fontWeight: 600,
              color: 'var(--color-danger)',
              lineHeight: 1.45,
            }}
          >
            {error}
          </div>
        )}

        {DEMO_MODE ? (
          <button
            type="button"
            onClick={onStartDemo}
            disabled={isLoggingIn}
            style={{ width: '100%', padding: '13px 16px', borderRadius: 'var(--radius-md)', backgroundColor: 'var(--color-brand)', color: '#FFFFFF', fontSize: '14px', fontWeight: 700, cursor: isLoggingIn ? 'wait' : 'pointer' }}
          >
            {isLoggingIn ? 'Opening demo…' : 'Explore the demo'}
          </button>
        ) : <form onSubmit={onSubmit} style={{ display: 'flex', flexDirection: 'column', gap: '12px', textAlign: 'left' }}>
          <label style={{ fontSize: '12px', fontWeight: 700, color: 'var(--text-primary)' }}>
            Work email
            <input
              type="email"
              required
              autoComplete="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="you@company.com"
              style={{
                marginTop: '6px',
                width: '100%',
                padding: '11px 12px',
                borderRadius: 'var(--radius-sm)',
                border: '1px solid var(--border-subtle)',
                fontSize: '14px',
              }}
            />
          </label>
          <label style={{ fontSize: '12px', fontWeight: 700, color: 'var(--text-primary)' }}>
            Password
            <div style={{ position: 'relative', marginTop: '6px' }}>
              <input
                type={showPassword ? 'text' : 'password'}
                required
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="••••••••"
                style={{
                  width: '100%',
                  padding: '11px 58px 11px 12px',
                  borderRadius: 'var(--radius-sm)',
                  border: '1px solid var(--border-subtle)',
                  fontSize: '14px',
                }}
              />
              <button
                type="button"
                aria-label={showPassword ? 'Hide password' : 'Show password'}
                aria-pressed={showPassword}
                onClick={() => setShowPassword((visible) => !visible)}
                style={{
                  position: 'absolute',
                  top: '50%',
                  right: '10px',
                  transform: 'translateY(-50%)',
                  color: 'var(--text-secondary)',
                  fontSize: '12px',
                  fontWeight: 700,
                  background: 'transparent',
                  cursor: 'pointer',
                }}
              >
                {showPassword ? 'Hide' : 'Show'}
              </button>
            </div>
          </label>
          <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: '-4px' }}>
            <a href="/forgot-password" style={{ fontSize: '12px', color: 'var(--color-brand)', fontWeight: 600 }}>
              Forgot password?
            </a>
          </div>
          <button
            type="submit"
            disabled={isLoggingIn}
            style={{
              marginTop: '8px',
              width: '100%',
              padding: '13px 16px',
              borderRadius: 'var(--radius-md)',
              backgroundColor: 'var(--color-brand)',
              color: '#FFFFFF',
              fontSize: '14px',
              fontWeight: 700,
              opacity: isLoggingIn ? 0.7 : 1,
              cursor: isLoggingIn ? 'wait' : 'pointer',
            }}
          >
            {isLoggingIn ? 'Signing in…' : 'Sign in'}
          </button>
        </form>}

        {!DEMO_MODE && (setupAvailable ? (
          <div style={{ marginTop: '18px' }}>
            <button type="button" onClick={onRequestSetup} disabled={setupBusy} style={{ color: 'var(--color-brand)', fontWeight: 700, fontSize: '12.5px', background: 'transparent', cursor: setupBusy ? 'wait' : 'pointer' }}>
              {setupBusy ? 'Sending setup link…' : 'Set up this Zellovest workspace'}
            </button>
            {setupMessage && <p role="status" style={{ marginTop: '8px', fontSize: '12px', color: 'var(--text-secondary)' }}>{setupMessage}</p>}
          </div>
        ) : (
          <p style={{ marginTop: '18px', fontSize: '12.5px', color: 'var(--text-secondary)' }}>
            New to the team? Ask a member for an invite link.
          </p>
        ))}

        {!DEMO_MODE && DEMO_URL && (
          <p style={{ marginTop: '18px', fontSize: '13px' }}>
            <a href={DEMO_URL} style={{ color: 'var(--color-brand)', fontWeight: 700 }}>
              Explore the demo
            </a>
          </p>
        )}

        <p
          style={{
            marginTop: '22px',
            paddingTop: '18px',
            borderTop: '1px solid var(--border-subtle)',
            fontSize: '11.5px',
            color: 'var(--text-muted)',
            lineHeight: 1.5,
          }}
        >
          {DEMO_MODE ? 'Sample data is shared with other visitors and resets daily.' : 'Protected by local authentication · Authorized procurement team members only.'}
        </p>
      </div>
    </div>
  );
}
