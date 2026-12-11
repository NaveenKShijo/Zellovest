'use client';

import { useCallback, useEffect, useState } from 'react';
import { useApi, type SyntheticForecastLine } from '@/lib/api';
import { forecastWindow } from '@/lib/syntheticForecastWindows';
import { useAuth } from '@/contexts/AuthContext';
import styles from '@/app/licenses/licenses.module.css';

/** Calculate and display saved forecasts for the demo product scenarios. */
export function SyntheticProductForecasts({ contractId }: { contractId?: string }) {
  const api = useApi();
  const { user } = useAuth();
  const [lines, setLines] = useState<SyntheticForecastLine[]>([]);
  const [task, setTask] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [starting, setStarting] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState(false);
  const [loadError, setLoadError] = useState('');
  const load = useCallback(async () => {
    try {
      setLines(await api.negotiation.syntheticForecasts(contractId));
      setLoadError('');
    }
    catch (err) {
      setLoadError(err instanceof Error ? err.message : 'Could not load forecasts.');
    }
    finally { setLoading(false); }
  }, [api, contractId]);
  useEffect(() => {
    // Load the tenant's persisted results when this view is mounted.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);
  useEffect(() => {
    if (!task) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const result = await api.negotiation.seatForecastRefreshStatus(task);
        if (!active) return;
        if (result.status === 'completed') {
          setTask(null); setMessage(`Saved forecasts for ${result.forecasts_written ?? 0} product lines.`); await load();
        } else if (result.status === 'failed') {
          setTask(null); setError(true); setMessage(result.message || 'Forecast failed.');
        } else { timer = setTimeout(poll, 3000); }
      } catch (err) {
        if (active) { setTask(null); setError(true); setMessage(err instanceof Error ? err.message : 'Could not check forecast progress.'); }
      }
    };
    void poll();
    return () => { active = false; clearTimeout(timer); };
  }, [api, task, load]);
  const calculate = async () => {
    setStarting(true); setError(false); setMessage('Calculating simulated forecasts…');
    try { const result = await api.negotiation.startSyntheticForecasts(contractId); setTask(result.task_id); }
    catch (err) { setError(true); setMessage(err instanceof Error ? err.message : 'Could not start forecast.'); }
    finally { setStarting(false); }
  };
  const section = (items: SyntheticForecastLine[]) => items.length ? <div className={styles.results}>
    {items.map((line) => <div key={line.contract_line_id} className={styles.result}>
      <span><strong>{line.vendor_name} · {line.product_name}</strong><small>Contract {line.contract_number} · Renews {line.renewal_date} ({line.days_until_renewal} days)</small></span>
      <span className={styles.right}><strong>{line.forecast ? `${line.forecast.recommended_seats} seats` : 'Not calculated'}</strong><small>{line.forecast ? `Simulated ${line.forecast.current_seats} assigned · ${line.forecast.forecast_date}` : 'Calculate to generate a demo forecast'}</small>{line.forecast && line.forecast.horizon_days > 120 && <small>Beyond the model’s trained horizon</small>}</span>
    </div>)}
  </div> : <p className={styles.muted}>No contract lines in this window.</p>;
  return <div className={styles.page}>
    <div className={styles.notice}>{user?.isDemo ? 'These sample forecasts are provided for the demo. New forecasts are unavailable in this workspace.' : 'Demo forecasts use a simulated organization of approximately 100 employees, synthetic assignments and usage, and assumed prices and penalties. Seat counts do not describe your organization’s actual usage.'}</div>
    <div className={styles.actions}><button className={styles.primary} type="button" onClick={calculate} disabled={starting || !!task || user?.isDemo}>{task || starting ? 'Calculating…' : 'Calculate demo forecasts'}</button><button className={styles.secondary} type="button" onClick={() => void load()}>Reload results</button></div>
    {message && <div className={styles.notice} role={error ? 'alert' : 'status'}>{message}</div>}
    {loadError && <div className={styles.notice} role="alert">Could not load contract lines: {loadError}</div>}
    {loading ? <p>Loading contract lines…</p> : loadError ? null : contractId ? section(lines) : [30, 60, 90, 120].map((limit) => <section className={styles.card} key={limit}><h2>{limit === 30 ? 'Next 30 days' : `${limit - 29}–${limit} days`}</h2>{section(lines.filter((line) => forecastWindow(line.days_until_renewal) === limit))}</section>)}
  </div>;
}
