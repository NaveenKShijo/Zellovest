'use client';

/**
 * Custom-auth API client (invite-only onboarding, public signup removed).
 *
 * Learning map — what happens on the wire:
 * - login: POST JSON { email, password } → 200
 *   { access_token, refresh_token, expires_in_minutes, user } or 401 JSON detail.
 * - refresh: POST JSON { refresh_token } → a new access + refresh pair;
 *   401 when the refresh token is expired, revoked, or the wrong token type.
 * - me: GET with `Authorization: Bearer <jwt>` → the backend verifies the
 *   HS256 signature + exp, then loads the user row.
 * - invites (member): POST /auth/invites with Bearer → 201
 *   { email, invite_token, expires_at }. The raw token is shown once;
 *   only its SHA-256 hash is stored server-side.
 * - invites (public): GET /auth/invites/validate?token=… → invited email;
 *   POST /auth/invites/accept { token, name, password } → AuthResponse.
 *
 * Base URL: same-origin `/api/v1` (Next rewrites proxy to the ingestion
 * gateway at INGESTION_API_URL). Override with NEXT_PUBLIC_API_BASE.
 */

import type { AuthResponse, AuthUser, InviteResponse, InviteStatus } from '@/types';

const API_BASE = process.env.NEXT_PUBLIC_API_BASE || '/api';

/** Error returned by an auth endpoint, including its HTTP status. */
export class AuthRequestError extends Error {
  constructor(public readonly status: number, message: string) {
    super(message);
    this.name = 'AuthRequestError';
  }
}

/**
 * Frictionless sandbox entry: POST /auth/demo with no body. The backend
 * finds or auto-creates the demo account and returns its JWT — visitors
 * never type (or see) any email or password.
 */
export async function demoLoginRequest(): Promise<AuthResponse> {
  const response = await fetch(`${API_BASE}/v1/auth/demo`, { method: 'POST' });
  if (!response.ok) throw new Error(await parseError(response));
  return (await response.json()) as AuthResponse;
}

async function parseError(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown; message?: unknown };
    if (typeof body.detail === 'string') return body.detail;
    if (typeof body.message === 'string') return body.message;
  } catch {
    // Non-JSON error body: fall through to the status fallback.
  }
  return `Request failed (HTTP ${response.status})`;
}

export async function loginRequest(email: string, password: string): Promise<AuthResponse> {
  const response = await fetch(`${API_BASE}/v1/auth/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password }),
  });
  if (!response.ok) throw new Error(await parseError(response));
  return (await response.json()) as AuthResponse;
}

export async function requestPasswordReset(email: string): Promise<void> {
  const response = await fetch(`${API_BASE}/v1/auth/password/forgot`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email }),
  });
  if (!response.ok) throw new Error(await parseError(response));
}

export async function resetPassword(token: string, password: string): Promise<void> {
  const response = await fetch(`${API_BASE}/v1/auth/password/reset`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token, password }),
  });
  if (!response.ok) throw new Error(await parseError(response));
}

export async function meRequest(accessToken: string): Promise<AuthUser> {
  const response = await fetch(`${API_BASE}/v1/auth/me`, {
    headers: { Authorization: `Bearer ${accessToken}` },
    cache: 'no-store',
  });
  if (!response.ok) throw new Error(await parseError(response));
  return (await response.json()) as AuthUser;
}

export async function createInviteRequest(accessToken: string, email: string): Promise<InviteResponse> {
  const response = await fetch(`${API_BASE}/v1/auth/invites`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${accessToken}` },
    body: JSON.stringify({ email }),
  });
  if (!response.ok) throw new Error(await parseError(response));
  return (await response.json()) as InviteResponse;
}

export async function validateInviteRequest(token: string): Promise<InviteStatus> {
  const response = await fetch(`${API_BASE}/v1/auth/invites/validate?token=${encodeURIComponent(token)}`, {
    cache: 'no-store',
  });
  if (!response.ok) throw new Error(await parseError(response));
  return (await response.json()) as InviteStatus;
}

export async function acceptInviteRequest(token: string, name: string, password: string): Promise<AuthResponse> {
  const response = await fetch(`${API_BASE}/v1/auth/invites/accept`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token, name, password }),
  });
  if (!response.ok) throw new Error(await parseError(response));
  return (await response.json()) as AuthResponse;
}

/** Ask the backend to email a single-use first-account setup link. */
export async function requestInitialSetupLink(): Promise<string> {
  const response = await fetch(`${API_BASE}/v1/auth/setup/link`, { method: 'POST' });
  if (!response.ok) throw new Error(await parseError(response));
  const body = (await response.json()) as { message: string };
  return body.message;
}

/** Validate the expiring first-account setup token. */
export async function validateInitialSetupRequest(token: string): Promise<InviteStatus> {
  const response = await fetch(`${API_BASE}/v1/auth/setup/validate?token=${encodeURIComponent(token)}`, {
    cache: 'no-store',
  });
  if (!response.ok) throw new Error(await parseError(response));
  return (await response.json()) as InviteStatus;
}

/** Create the initial account and return its authenticated session. */
export async function completeInitialSetupRequest(
  token: string,
  name: string,
  password: string,
): Promise<AuthResponse> {
  const response = await fetch(`${API_BASE}/v1/auth/setup/complete`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token, name, password }),
  });
  if (!response.ok) throw new Error(await parseError(response));
  return (await response.json()) as AuthResponse;
}

export async function refreshTokenRequest(refreshToken: string): Promise<AuthResponse> {
  const response = await fetch(`${API_BASE}/v1/auth/refresh`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ refresh_token: refreshToken }),
  });
  if (!response.ok) {
    throw new AuthRequestError(response.status, await parseError(response));
  }
  return (await response.json()) as AuthResponse;
}
