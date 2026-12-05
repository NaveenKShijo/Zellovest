'use client';

import { useEffect, useMemo, useState } from 'react';
import Link from 'next/link';
import { useApi } from '@/lib/api';
import type { PersistedSeatForecast } from '@/types';
import { forecastAmount, latestForecasts } from '@/lib/forecastView';
import styles from './licenses.module.css';

const amount = forecastAmount;
const percent = (value: number | string | null) => value == null || !Number.isFinite(Number(value)) ? 'Not available' : `${(Number(value) * 100).toFixed(1)}%`;
/** Make backend provenance values readable in the forecast details panel. */
const qualityLabel = (value: string) => value.replaceAll('_', ' ').replaceAll(':', ' · ');

/** Decision workspace for the persisted, department-level model outputs. */
export default function LicensesPage() {
  const api = useApi();
  const [rows, setRows] = useState<PersistedSeatForecast[]>([]);
  const [status, setStatus] = useState<'loading' | 'ready' | 'error'>('loading');
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);
  const [search, setSearch] = useState('');
  const [selected, setSelected] = useState('');
  const [showHistory, setShowHistory] = useState(false);
  const [horizon, setHorizon] = useState('all');
  const [sort, setSort] = useState<'recent' | 'reduction' | 'risk'>('recent');
  const [loadedAt, setLoadedAt] = useState<number | null>(null);
  const [forecastTask, setForecastTask] = useState<string | null>(null);
  const [forecastMessage, setForecastMessage] = useState('');
  const [forecastError, setForecastError] = useState(false);
  const [startingForecast, setStartingForecast] = useState(false);

  useEffect(() => {
    let active = true;
    api.negotiation.seatForecasts().then((data) => {
      if (active) { setRows(data); setLoadedAt(Date.now()); setStatus('ready'); }
    }).catch((err: unknown) => {
      if (active) { setError(err instanceof Error ? err.message : 'Please try again.'); setStatus('error'); }
    });
    return () => { active = false; };
  }, [api, retry]);

  useEffect(() => {
    if (!forecastTask) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const result = await api.negotiation.seatForecastRefreshStatus(forecastTask);
        if (!active) return;
        if (result.status === 'completed') {
          setForecastTask(null);
          setForecastMessage(result.forecasts_written ? `Forecasts updated for ${result.forecasts_written} groups.` : 'No eligible renewal forecasts were found.');
          setRetry((value) => value + 1);
        } else if (result.status === 'failed') {
          setForecastTask(null);
          setForecastError(true);
          setForecastMessage(result.message || 'Forecast refresh failed.');
        } else {
          setForecastMessage(result.stage === 'forecasting' ? 'Calculating forecasts…' : 'Refreshing usage features…');
          timer = setTimeout(poll, 3000);
        }
      } catch (err) {
        if (active) { setForecastTask(null); setForecastError(true); setForecastMessage(err instanceof Error ? err.message : 'Could not check forecast progress.'); }
      }
    };
    void poll();
    return () => { active = false; clearTimeout(timer); };
  }, [api, forecastTask]);

  const startForecast = async () => {
    setStartingForecast(true); setForecastError(false); setForecastMessage('Starting forecast refresh…');
    try {
      const result = await api.negotiation.refreshSeatForecasts();
      setForecastTask(result.task_id);
    } catch (err) {
      setForecastError(true); setForecastMessage(err instanceof Error ? err.message : 'Could not start forecast refresh.');
    } finally { setStartingForecast(false); }
  };

  const filtered = useMemo(() => {
    const matches = (showHistory ? rows : latestForecasts(rows)).filter((row) => `${row.vendor_name} ${row.department ?? ''}`.toLowerCase().includes(search.trim().toLowerCase()) && (horizon === 'all' || String(row.retention_curve?.horizon_days ?? 'unknown') === horizon));
    if (sort === 'reduction') matches.sort((a, b) => (b.current_seats - b.recommended_seats) - (a.current_seats - a.recommended_seats));
    if (sort === 'risk') matches.sort((a, b) => Number(b.trueup_risk_amount ?? 0) - Number(a.trueup_risk_amount ?? 0));
    return matches;
  }, [rows, search, showHistory, horizon, sort]);
  const horizons = useMemo(() => [...new Set(rows.map((row) => row.retention_curve?.horizon_days).filter((value): value is number => typeof value === 'number'))].sort((a, b) => b - a), [rows]);
  const forecast = filtered.find((row) => row.id === selected) ?? filtered[0];
  const forecastAge = forecast && loadedAt != null ? Math.floor((loadedAt - Date.parse(`${forecast.forecast_date}T00:00:00Z`)) / 86400000) : 0;
  const retryLoad = () => { setStatus('loading'); setRetry((value) => value + 1); };
  const prompt = forecast ? `Help me review the ${forecast.vendor_name} license renewal forecast for ${forecast.department || 'the department'}. The ${forecast.forecast_date} forecast recommends ${forecast.recommended_seats} seats from ${forecast.current_seats} assigned seats. Investigate renewal timing, contract terms and true-up penalties with sources.` : '';
  return <main className={styles.page}>
    <header className={styles.header}><div><span className={styles.eyebrow}>RENEWAL INTELLIGENCE</span><h1>License forecasting</h1><p>Review seat commitments, potential savings and the cost of demand exceeding your commitment.</p></div><div className={styles.actions}><button type="button" className={styles.primary} onClick={startForecast} disabled={startingForecast || !!forecastTask}>Calculate latest forecasts</button><button type="button" className={styles.secondary} onClick={retryLoad} disabled={status === 'loading'}>Reload results</button></div></header>
    {forecastMessage && <div className={styles.notice} role={forecastError ? 'alert' : 'status'}>{forecastMessage}</div>}
    {status === 'loading' && <div className={styles.state} role="status">Loading forecast results…</div>}
    {status === 'error' && <div className={styles.state} role="alert"><h2>Could not load forecasts</h2><p>{error}</p><button className={styles.secondary} onClick={retryLoad}>Try again</button></div>}
    {status === 'ready' && rows.length === 0 && <div className={styles.state}><h2>No forecasts for this organization yet</h2><p>No forecast records were returned for your signed-in organization. If a forecast was already generated, check that the forecasting worker and application use the same database and organization, then refresh this page.</p><div className={styles.actions}><button type="button" className={styles.secondary} onClick={retryLoad}>Refresh forecasts</button><Link href="/integrations">Review integrations →</Link></div></div>}
    {status === 'ready' && rows.length > 0 && <><div className={styles.notice}>Forecasts are shown by department and run. The current model output does not identify a product, renewal date or currency, so verify the contract, timing and currency before making a commitment.</div><div className={styles.layout}>
      <section className={styles.card} aria-labelledby="portfolio"><div className={styles.sectionHead}><div><span className={styles.eyebrow}>PORTFOLIO</span><h2 id="portfolio">Forecast results</h2></div><span>{filtered.length} results</span></div><label className={styles.label} htmlFor="forecast-search">Search vendor or department</label><input id="forecast-search" value={search} onChange={(event) => setSearch(event.target.value)} placeholder="Search forecasts" /><label className={styles.label} htmlFor="forecast-horizon">Forecast horizon</label><select id="forecast-horizon" value={horizon} onChange={(event) => setHorizon(event.target.value)}><option value="all">All horizons</option>{horizons.map((h) => <option value={h} key={h}>T-{h}</option>)}<option value="unknown">Not available</option></select><label className={styles.label} htmlFor="forecast-sort">Sort results</label><select id="forecast-sort" value={sort} onChange={(event) => setSort(event.target.value as typeof sort)}><option value="recent">Most recent</option><option value="reduction">Largest seat reduction</option><option value="risk">Highest expected true-up cost</option></select><label className={styles.history}><input type="checkbox" checked={showHistory} onChange={(event) => setShowHistory(event.target.checked)} /> Show earlier runs</label><p className={styles.muted}>By default, the latest run for each vendor, department and horizon is shown. Compare financial values only after confirming their currency.</p>
      {filtered.length === 0 ? <p className={styles.muted}>No forecasts match your search.</p> : <div className={styles.results}>{filtered.map((row) => <button key={row.id} type="button" aria-pressed={forecast?.id === row.id} className={`${styles.result} ${forecast?.id === row.id ? styles.selected : ''}`} onClick={() => setSelected(row.id)}><span><strong>{row.vendor_name}</strong><small>{row.department || 'Department not specified'} · {row.forecast_date}</small></span><span className={styles.right}><strong>{row.data_quality === 'missing_assignments' ? 'Seat data unavailable' : `${row.recommended_seats} seats`}</strong><small>{row.method === 'heuristic_contract_based' ? `Low confidence · ${qualityLabel(row.data_quality)}` : `from ${row.current_seats} · risk ${amount(row.trueup_risk_amount)}`}</small></span></button>)}</div>}</section>
      {forecast && <section className={styles.detail} aria-label="Selected forecast"><div className={styles.card}><span className={styles.eyebrow}>COMMITMENT RECOMMENDATION</span><h2>{forecast.vendor_name}</h2><p className={styles.muted}>{forecast.department || 'Department not specified'} · Forecast run {forecast.forecast_date}{forecast.retention_curve?.horizon_days != null ? ` · T-${forecast.retention_curve.horizon_days}` : ' · Horizon not available'}</p>{forecastAge > 30 && <p className={styles.notice}>This forecast is over 30 days old. Check for a newer run and changes in usage before using it.</p>}{forecast.method === 'heuristic_contract_based' ? forecast.data_quality === 'missing_assignments' ? <p className={styles.notice}>No active assignment records were available. The stored zero seats reflect missing source data and should not be used as a commitment recommendation. Data status: {qualityLabel(forecast.data_quality)}.</p> : <p className={styles.notice}>Low-confidence contract baseline: {forecast.recommended_seats} seats matches the currently observed assignments. Data status: {qualityLabel(forecast.data_quality)}{forecast.data_quality === 'insufficient_usage' && forecast.retention_curve?.okta_login_coverage != null ? `; Okta login coverage is ${percent(forecast.retention_curve.okta_login_coverage)}.` : '.'} Demand and financial estimates are unavailable for this fallback.</p> : forecast.data_quality !== 'complete' && forecast.data_quality !== 'unknown' ? <p className={styles.notice}>The model ran with partial data: {qualityLabel(forecast.data_quality)}.</p> : forecast.data_quality === 'unknown' && <p className={styles.notice}>Input quality was not recorded for this earlier forecast.</p>}<div className={styles.commit}><strong>{forecast.recommended_seats}</strong><span>recommended seats<br />compared with {forecast.current_seats} assigned seats<br /><b>{forecast.recommended_seats - forecast.current_seats > 0 ? '+' : ''}{forecast.recommended_seats - forecast.current_seats} seats</b></span></div><p className={styles.muted}>This recommendation is not an authorization to change the contract. Financial values are estimates in the model’s input currency; currency is not recorded.</p><div className={styles.metrics}><Metric title="Estimated savings" value={forecast.method === 'heuristic_contract_based' ? 'Not available' : amount(forecast.savings_estimate)} text="Compared with the cost of current assigned seats, after expected true-up costs." /><Metric title="Expected shelfware" value={forecast.method === 'heuristic_contract_based' ? 'Not available' : amount(forecast.shelfware_amount)} text="Expected cost of committed seats that go unused." /><Metric title="Expected true-up cost" value={forecast.method === 'heuristic_contract_based' ? 'Not available' : amount(forecast.trueup_risk_amount)} text="Expected cost when demand exceeds the commitment, including the modeled penalty." /></div></div>
      <div className={styles.card}><h3>Demand and uncertainty</h3><p className={styles.muted}>{forecast.method === 'heuristic_contract_based' ? 'This fallback does not estimate demand or financial exposure. Its low confidence tier describes the limited input data, not a probability.' : 'The optimizer uses predicted seat demand and a true-up penalty assumption. Recorded confidence is the model-estimated chance demand will not exceed the recommended seats; it is not a guarantee. Confirm the applied penalty rate with the contract owner.'}</p><SeatComparison current={forecast.current_seats} recommended={forecast.recommended_seats} demand={forecast.retention_curve?.expected_demand} /><div className={styles.facts}><span>Expected demand <strong>{forecast.method === 'heuristic_contract_based' ? 'Not available' : forecastAmount(forecast.retention_curve?.expected_demand)}</strong></span><span>{forecast.method === 'heuristic_contract_based' ? 'Confidence tier' : 'Chance demand fits commitment'} <strong>{forecast.method === 'heuristic_contract_based' ? forecast.forecast_confidence_tier : percent(forecast.confidence)}</strong></span><span>Forecast method <strong>{qualityLabel(forecast.method)}</strong></span><span>Data quality <strong>{qualityLabel(forecast.data_quality)}</strong></span><span>Model version <strong>{forecast.method === 'heuristic_contract_based' ? 'Not used' : forecast.model_version || 'Not available'}</strong></span><span>Generated <strong>{forecast.created_at ? new Date(forecast.created_at).toLocaleString() : 'Not available'}</strong></span><span>Expected unused seats <strong>{forecast.method === 'heuristic_contract_based' ? 'Not available' : forecastAmount(forecast.retention_curve?.expected_shelfware_seats)}</strong></span><span>Expected seats above commitment <strong>{forecast.method === 'heuristic_contract_based' ? 'Not available' : forecastAmount(forecast.retention_curve?.expected_trueup_seats)}</strong></span></div>
      {(forecast.retention_curve?.departments ?? []).length > 0 ? <div className={styles.tableWrap}><table><caption>Department demand and available model intervals</caption><thead><tr><th scope="col">Department</th><th scope="col">Expected seats</th><th scope="col">Retention</th><th scope="col">Model interval</th></tr></thead><tbody>{forecast.retention_curve?.departments?.map((dept, i) => <tr key={`${dept.department}-${i}`}><th scope="row">{dept.department}</th><td>{dept.expected_retained_seats}</td><td>{percent(dept.survival_probability)}</td><td>{dept.confidence_intervals?.length ? dept.confidence_intervals.map((interval) => `${Math.round(interval.level * 100)}%: ${interval.lower_seats}–${interval.upper_seats}`).join('; ') : 'Not available'}</td></tr>)}</tbody></table></div> : <p className={styles.muted}>No demand intervals were returned for this run.</p>}<p className={styles.muted}>Renewal date, product, penalty rate and comparable checkpoints are not included in the current forecast record.</p></div>
      <div className={styles.card}><h3>Next steps</h3><p className={styles.muted}>Review the contract’s seat and true-up terms before deciding on a renewal commitment.</p><div className={styles.actions}><Link className={styles.primary} href={`/assistant?prompt=${encodeURIComponent(prompt)}&vendorId=${encodeURIComponent(forecast.vendor_id)}`}>Ask renewal agent →</Link><Link className={styles.secondary} href={`/renewals?search=${encodeURIComponent(forecast.vendor_name)}`}>Open renewal timeline</Link></div></div></section>}
    </div></>}
  </main>;
}

function SeatComparison({ current, recommended, demand }: { current: number; recommended: number; demand?: number }) {
  const items = [
    { label: 'Currently assigned', value: current },
    { label: 'Recommended commitment', value: recommended },
    ...(demand != null && Number.isFinite(Number(demand)) ? [{ label: 'Expected demand', value: Number(demand) }] : []),
  ];
  const max = Math.max(1, ...items.map((item) => item.value));
  return <div className={styles.comparison} aria-label="Seat comparison">{items.map((item) => <div className={styles.comparisonRow} key={item.label}><span>{item.label}</span><div className={styles.track} aria-hidden="true"><div className={styles.bar} style={{ width: `${Math.max(0, item.value) / max * 100}%` }} /></div><strong>{amount(item.value)}</strong></div>)}</div>;
}

function Metric({ title, value, text }: { title: string; value: string; text: string }) {
  return <div className={styles.metric}><span>{title}</span><strong>{value}</strong><small>{text}</small></div>;
}
